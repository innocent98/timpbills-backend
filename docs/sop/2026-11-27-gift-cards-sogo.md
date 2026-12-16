# SOP: gift card purchases on Sogo (2026-11-27)

## What shipped
Users buy gift cards from their wallet through Sogo (sogo.africa). Behind `BILL_GIFT_CARDS_ENABLED` (default off).
- **Branch:** `feature/sogo-gift-cards`, PR to `develop`.
- **Spec:** `docs/superpowers/specs/2026-11-27-sogo-gift-cards-design.md`, approved by Adebayo 2026-11-27.
- **Plan:** `docs/superpowers/plans/2026-11-27-sogo-gift-cards.md`.
- **FE guide:** `docs/fe-integration-guide-gift-cards.md`.

Selling cards to Sogo (trade-in) is out of scope; Sogo keeps it invite-only.

## Why
Adebayo wants gift cards in the app. Sogo is Nigerian, prices and settles in naira, and has a free sandbox. Reloadly does not serve Nigeria.

## How
| Decision | Why / rejected alternative |
|---|---|
| Reuse `BillService._execute_bill` (pending tx, spend lock, wallet `FOR UPDATE` debit, Payment row, processing) | Rejected: a separate debit path that would duplicate the most security-critical code |
| Own webhook `/webhooks/sogo` and own sweep `reconcile_gift_cards`; `gift_card` is NOT in `REFUNDABLE_ON_FAILURE` | The VTPass sweep calls VTPass `requery`; its "not found" would refund a delivered card |
| Sogo `Idempotency-Key` = `uuid5(namespace, tx.reference)`, stored in `meta.sogo_idempotency_key` before the buy call | Sogo has no client-reference field and echoes only the key in webhooks |
| User pays Sogo cost + `GIFT_CARD_MARKUP_PERCENT` (fee rounds up to the kobo, stored in `tx.fee`); `expected_amount_ngn = amount - fee` | Sogo fails the buy "safely" if its live cost is higher |
| Live `calculate` at purchase; `PRICE_CHANGED` 409 before any tx row | Same guarantee as other bills; quotes are cached 60 s for browsing only |
| Sogo `completed` = tx `success`, codes fetched afterwards by a task (`codes_status` pending → delivered, ops_review after 24 h) | Money is settled at Sogo; the webhook has a 15 s budget and never carries codes |
| A 404 alone never refunds. Acknowledged + 404 holds; unacknowledged after 30 min replays the buy with the same key and body; refund only on a definitive rejection | Lead's rule (the #43 lesson). Sogo sandbox GET always 404s, so webhook state must win |
| A replay refunds only on an allow-listed Sogo code (`_DEFINITIVE_REPLAY_CODES`). Any other 400/422, an idempotency/duplicate/conflict code, or a rejection after the order was acknowledged HOLDS and counts toward 5 replays / 6 h, then ops review | Final review C1: a bare 400/422 does not prove no order exists; refunding it could pay twice |
| Manual admin refund on a `pending`/`processing` gift card returns 409 `GIFT_CARD_IN_FLIGHT` (requery first). Sogo `completed` on a tx that already has a refund row goes to ops review, no codes fetched | Final review I1: card delivered plus refund kept |
| Reconcile and pending-code sweeps order by `created_at`, skip `needs_ops_review` rows, isolate errors per row; a tx with no idempotency key is flagged once | Final review I2/m1: starvation and one bad row killing the run |
| Sogo webhook dedupe id is stored as `sogo:<id>`; `GIFT_CARD_MARKUP_PERCENT` must be 0 to 100; admin requery defers (no 500) on KYC cap | Final review m7/m9/m8 |
| Refund row, wallet credit, `meta.refund_reference` and the `failed` transition commit together under the tx lock (`WalletService.credit(commit=False)`) | Review found a double-refund race when the transition committed first |
| Webhook dedupe reprocesses an event whose earlier attempt did not finish (`processed=False`) | A 422 retry (KYC cap) was otherwise swallowed as `deduped`, so no refund was ever issued |
| Refund/failed after `success`, unknown Sogo status, non-pending result via a VTPass path → `needs_ops_review`, no money moves | The user may hold the code; VTPass must never finalise a gift card |
| Velocity: per tx ₦200k, ₦300k and 5 purchases per rolling 24 h, no gift cards in the first 24 h of an account, quantity 1 to 5; per-user Redis lock around check and insert, fail closed | Gift cards are a fraud cash-out target. Adebayo kept the defaults 2026-11-27 |
| Codes in app only: never logged, pushed, emailed or on receipts; admin masks every item field | Cash-equivalent secrets |
| No referral credit for gift card purchases | Cash-out abuse risk |

## What's involved
- **Integration:** `app/integrations/sogo/` (client, schemas, fake, factory, signature).
- **Services:**
  - `app/services/gift_card_service.py`: catalogue, pricing, velocity, lock, `GiftCardFinaliser`, `GiftCardCodeStore`, `find_gift_card_tx`.
  - `app/services/bill_service.py`: `purchase_gift_card`, and the gift_card branch of `apply_provider_result`.
  - `app/services/delivered_items.py`: `parse_gift_card_codes`.
  - `app/services/wallet_service.py`: `credit(commit=)`.
  - `app/services/admin_service.py`: `_requery_gift_card`.
- **API:**
  - `app/api/v1/endpoints/gift_cards.py`: countries, products, quote, purchase.
  - `app/api/v1/endpoints/webhooks.py`: Sogo handler, plus the VTPass guard.
  - `app/schemas/gift_cards.py` and `app/api/deps.py`.
- **Workers:**
  - `app/workers/tasks/gift_card_tasks.py`: `fetch_gift_card_codes`, `reconcile_gift_cards`, `fetch_pending_gift_card_codes`.
  - Beat entries in `app/workers/celery_app.py`, each every 120 s.
- **Masking:** `app/utils/masking.py` (gift card items fully masked; `gift_card_codes` scrubbed).
- **Migration:** `alembic/versions/202611270100_add_gift_card_tx_type.py` adds `gift_card` to `tx_type_enum`. The downgrade is a no-op.
- **Settings:** `config.py`: `BILL_GIFT_CARDS_ENABLED`, `SOGO_BASE_URL`, `SOGO_SECRET_KEY`, `SOGO_WEBHOOK_SECRET`, `GIFT_CARD_MARKUP_PERCENT`, `GIFT_CARD_ALLOWED_COUNTRIES`, `GIFT_CARD_ALLOWED_PRODUCT_IDS` and the `GIFT_CARD_*` limits.
- **Captures:** `scripts/capture_gift_cards.py` writes `docs/captures/gift-cards/`.

## Verification
- **Unit and API tests (touched files only; CI runs the suite):**
  - `tests/integrations/test_sogo_client.py`, `test_sogo_signature.py`
  - `tests/api/test_gift_cards_catalogue.py`, `test_gift_cards_purchase.py`, `test_webhooks_sogo.py`, `test_admin_requery_gift_card.py`
  - `tests/services/test_gift_card_pricing.py`, `test_gift_card_velocity.py`, `test_gift_card_finalise.py`
  - `tests/workers/test_gift_card_tasks.py`
- **Live app, fake Sogo:** 35 captures of the real local app with the fake Sogo client (signed webhook, refund row, limits). **Not Sogo sandbox:** no keys yet.
- **Not verified live:**
  - Sogo's real response shapes (the parsers are tolerant guesses).
  - Code retrieval (`GET /transactions/{ref}` always 404s in the sandbox, and live needs KYB).
  - The 24 h ops-review path.

## Operate / roll back
- **Enable on staging:** set `BILL_GIFT_CARDS_ENABLED=true`, `SOGO_BASE_URL=https://sandbox.sogo.africa/v1`, `SOGO_SECRET_KEY=sogo_sk_test_...` and `SOGO_WEBHOOK_SECRET=...` in `.env.staging`, encrypt (handoff section 5), PR to develop.
- **Register the webhook:** add `https://staging-api.timpbills.com/api/v1/webhooks/sogo` in the Sogo sandbox dashboard. Done for staging 2026-11-29 (#52). Sogo documents sandbox outcomes from the last 4 digits of `expected_amount_ngn` (0000 refunds, 9999 stays processing), **but on 2026-11-30 it did not apply to our buys**: 40000.05, 30900 and 95499.99 all completed (see the update below).
- **Production:** needs Sogo KYC tiers 2 and 3, KYB and a paid Agent Tier, then live keys, the live webhook URL and `GIFT_CARD_MARKUP_PERCENT` from Sogo's margins.
- **Production env (2026-12-15):** `.env.production.enc` now carries the Sogo live keys and `SOGO_BASE_URL=https://api.sogo.africa/v1` (Sogo docs: live keys `sogo_sk_live_` only work on `api.sogo.africa`, test keys only on `sandbox.sogo.africa`; a mismatch is 403 `environment_mismatch`). Live rate limit is 300 requests a minute. Sogo keys can be locked to IP addresses: add the production server's egress IP in the Sogo dashboard. Register `https://api.timpbills.com/api/v1/webhooks/sogo` as the live webhook. Takes effect only at the next production release. **Markup decision (2026-12-15, Adebayo "2% and zero"):** `GIFT_CARD_MARKUP_PERCENT=2` in both `.env.staging.enc` and `.env.production.enc` (fee rounds up to the kobo: ₦150,000 card costs ₦153,000, ₦3,999.99 costs ₦4,079.99). `BETTING_FEE_NGN` stays 0. Sogo's own margin on gift cards is unknown (ask Sogo); the markup is margin on top of Sogo's price, so it is not a loss while it is above our funding cost. Sogo pays about 0.05% on bet funding and 0.5% on ePIN: thin on purpose, revisit with real volume.
- **Kill switch:** remove the flag line (the tile hides through `/bills/services`). In-flight txs still finish through the webhook and sweeps, which do not check the flag.
- **Roll back code:** revert the PR. The enum value stays (it is harmless).
- **Ops:** search `needs_ops_review` on gift_card txs. Admin requery on a gift card reads Sogo and never replays or refunds on a 404. A manual refund uses the existing admin trigger.

## Follow-ups
- ~~Captures against the Sogo sandbox~~ done 2026-11-30 (see update below); refund and stays-processing still to run.
- Ask Sogo: why the sandbox outcome digits did not trigger for 40000.05, 30900 and 95499.99 (all completed), and how to simulate refunded and processing. Also: buy brand list, margins, wallet top-up method, the `gift_card_codes` element shape, buy error codes (price too high, out of stock), webhook retry policy.
- Card-funded purchase with auto-resume (v1 is wallet only).
- Encryption at rest for every delivered item (WAEC PINs included).
- `webhook_events.provider_event_id` is unique across providers; Sogo ids are now prefixed `sogo:` to avoid collisions.
- No admin path refunds a gift card stuck in `processing` (manual refund returns 409 `GIFT_CARD_IN_FLIGHT` by design); ops waits for Sogo `failed` or requeries. Decide whether ops needs a guarded force-fail.
- A sweep row that fails on every run is logged at WARNING only; consider flagging it for ops after N failures.

## Update 2026-11-30: real Sogo sandbox on staging

**What shipped:** #52 (sandbox keys and webhook secret on staging), [#53](https://github.com/innocent98/timpbills-backend/pull/53) `cc3d666` (catalogue parser fix), and sandbox captures `docs/captures/gift-cards-sandbox/` with the FE guide section "Real Sogo sandbox on staging".

**Why #53:** staging showed 0 products in every country. The real product body names the currency `currency_code`, which the guessed parser did not read, so every product was skipped. Logos (`logo_urls`, a list), redeem text (`redeem_instruction.concise`) and country flags (`country_flag_url`) were also unread. Fix in `app/integrations/sogo/client.py` (`_logo`, `_redeem_text`, extra keys); tests from the captured bodies in `tests/integrations/test_sogo_client.py`.

**Verified on staging (real sandbox):** 153 countries, 84 US products, quotes and their errors, a real purchase going `processing` to `success` through Sogo's signed webhook in about 1.5 s, idempotent replay, and the purchase errors (`INSUFFICIENT_BALANCE`, `PRICE_CHANGED`, missing PIN token or key, key conflict).

**Learned:**
- Sogo sandbox rate limit is **10 requests a minute** (`x-ratelimit-limit: 10`). The catalogue cache keeps normal use under it, but an empty catalogue is not cached.
- Pricing is `amount x 1560.45` plus a per-product fee or discount (Amex 6 month +₦1,545; Amex 12 month 1% under), so the naira price is not a fixed rate per dollar. The app must quote every change.
- Sogo's real webhook carries no codes. With `GET /transactions` 404 in sandbox, `codes_status` can never reach `delivered` on staging: every sandbox success ends in `ops_review` after 24 h. Code delivery is verifiable only on the first live purchase.

**Outcome simulation did not trigger:** after Adebayo funded ₦200k, two more buys were built to hit the documented sandbox outcomes: ₦30,900 (refund if kobo counts) and 3 x $19.41 = ₦95,499.99 (stays processing). Both completed; Sogo's webhooks show it received those exact amounts (`docs/captures/gift-cards-sandbox/32-sogo-webhooks-all-raw.json`). The real refund and processing paths stay unverified against Sogo. Staging test wallet left at ₦73,924.97; the three sandbox gift card rows will go to `ops_review` after 24 h (expected: codes are never deliverable in sandbox).

## Live test and webhook, 2026-12-16

- First live purchase (₦309 Mobile Legends NG, Sogo reference `GCBU202612161351S53578520`), run from a
  local server: Sogo marked it failed ("Gift card purchase failed.") about 4 minutes later and refunded it.
  The reconcile task refunded the customer in full. The live refund path works; a live delivery is not yet proven.
- Sogo disabled the production webhook because `https://api.timpbills.com/api/v1/webhooks/sogo` could not be
  reached: production still runs the 18 November release, which has no such route (404).
- Operate: after the production release, check the route answers (a plain GET should not be 404), then
  re-enable the webhook in the Sogo dashboard. Gift cards also settle by polling every 2 minutes
  (`reconcile_gift_cards`), which is what settled the test purchase with no webhook.
