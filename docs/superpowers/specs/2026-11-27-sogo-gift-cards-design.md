# Gift cards (buy) on Sogo: design

Date: 2026-11-27. Status: **approved by Adebayo 2026-11-27** ("Yes, keep them", relayed by
the lead), including the calls marked **(mine)** and the 404 replay rule in 5.7.
Repos: `timpbills-backend` (PR to `develop`), `timpbills` (commits on `main`, not pushed),
`timpbills-marketing` (admin label, only if needed).
Provider docs: https://developer.sogo.africa/ (`/products/gift-cards/buy`, `/docs`), read 2026-11-27.

## 1. Why

Adebayo wants Timpbills users to buy gift cards (Apple, Amazon, Steam and similar) from the
wallet. Sogo is the supplier: Nigerian, priced and paid in naira, free sandbox. Reloadly does
not serve Nigeria. Selling cards to Sogo (trade-in) is out of scope (invite-only, AML risk).

## 2. Goals, non-goals, anti-goals

- **Goals:** browse countries and brands, pick a denomination, see the final naira price,
  approve with the existing PIN window or biometrics, receive the code in the app, find it again
  in history.
- **Non-goals:** selling cards; card-funded purchase resume (wallet only at first, see 8.3);
  emailing codes; repeat ("pay again") for gift cards.
- **Anti-goals:** a code shown to anyone but the buyer (admins, logs, Sentry, push, receipts);
  a refund while Sogo may still deliver; a price charged that differs from the price shown;
  an easy cash-out path for a stolen account.

## 3. Sogo facts the design rests on

| Fact | Source |
|---|---|
| Live `https://api.sogo.africa/v1`, sandbox `https://sandbox.sogo.africa/v1`, `Authorization: Bearer sogo_sk_(live\|test)_...`; key prefix must match host (403 `environment_mismatch`) | docs |
| `GET /gift-cards/buy/countries`, `GET /gift-cards/buy/products?country_code=&search=`; response shapes **not documented** | docs |
| `POST /gift-cards/buy/calculate {product_id:int, amount, quantity 1-10}` returns `exact_unit_price_ngn`; docs suggest caching 1 to 2 min | docs |
| `POST /gift-cards/buy {product_id, amount, quantity, expected_amount_ngn}` + required `Idempotency-Key`; 201 `{status, message, transaction:{id, reference, status:{value:"processing"}, ...}}`; if live cost > expected it "fails safely" (code not documented) | docs |
| **No client reference field.** Sogo assigns `reference`. Webhooks echo our `idempotency_key`. Reconcile by `GET /transactions/{idempotency-key}`: 404 = never created | docs |
| Codes only from `GET /transactions/{reference}` → `gift_card_codes[]` ("numbers, pins, codes, claim URLs"; element keys **not documented**); never in webhooks | docs |
| Webhooks `transaction.completed`, `.failed` (then `.refunded`), `.refunded`, `.cancelled`, `ping`; `X-Sogo-Signature-256: sha256=<hex HMAC-SHA256(raw body)>`; 2xx within 15 s | docs |
| Error body `{"error":{"code","message","doc_url"}}`; `insufficient_funds` 422, `idempotency_request_in_progress` 409, `rate_limit_exceeded` / `polling_too_frequent` 429 (poll a tx at most every 10 s) | docs |
| Sandbox: outcome from last 4 digits of `expected_amount_ngn` (0000 refunds, 9999 stays processing, else completes); `GET /transactions/*` always 404; nothing persisted; 10 req/min | docs |

## 4. Approaches considered

1. **Reuse `_execute_bill` with a Sogo `provider_fn`, own webhook and own reconcile sweep
   (chosen).** Same wallet debit, row lock, idempotency sentinel, refund-as-row and
   notification code that every bill uses. Only the provider edges are new.
2. Separate gift card service with its own debit path. Rejected: duplicates the most
   security-critical code (debit, lock, refund) for no gain.
3. Push gift cards through the VTPass reconcile/webhook paths by adding the type to
   `REFUNDABLE_ON_FAILURE`. Rejected: that sweep always calls VTPass `requery`, which would
   return "not found" and refund a card Sogo may have delivered.

## 5. Backend design

### 5.1 Data

- `TransactionType.gift_card` (alembic `ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS
  'gift_card'` in an autocommit block, no-op downgrade, like `202610310100`).
- `tx.amount` = what the user pays; `tx.fee` = our markup; `amount - fee` = Sogo's cost, sent
  as `expected_amount_ngn`.
- `tx.meta`: `service_id="gift_card"`, `provider="sogo"`, `product_id`, `brand`, `product_name`,
  `country_code`, `currency`, `face_amount`, `quantity`, `unit_price_ngn`, `logo_url`,
  `redeem_instructions`, `sogo_idempotency_key`, `sogo_reference`, `sogo_status`,
  `codes_status` (`pending|delivered|ops_review`), `delivered_items`.
- **Idempotency-Key = `uuid5(SOGO_NAMESPACE, tx.reference)` (mine).** Deterministic, so a
  retry after a crash re-sends the same key, and it is a UUID as Sogo recommends. Stored in
  meta so the webhook and reconcile can find the tx (lookup on `meta.sogo_idempotency_key`
  restricted to `type=gift_card`; volume is small).
- Delivered items: one item per code, `{"kind":"gift_card","value":<code or card number>,
  "serial":<card number when separate>|null,"pin":<pin>|null,"url":<claim url>|null}`.
  The parser accepts several plausible key names because the shape is undocumented, and
  logs only key names (never values) when it cannot read an element.

### 5.2 Settings (all from env; nothing printed)

| Setting | Default | Use |
|---|---|---|
| `BILL_GIFT_CARDS_ENABLED` | `false` | Service flag `gift_card` in `/bills/services` |
| `SOGO_BASE_URL` | `https://sandbox.sogo.africa/v1` | Staging sandbox, production live |
| `SOGO_SECRET_KEY` | none | Bearer key |
| `SOGO_WEBHOOK_SECRET` | none | HMAC secret; webhook returns 500 when unset (like VTPass) |
| `GIFT_CARD_MARKUP_PERCENT` | `0` | Our margin on Sogo's cost |
| `GIFT_CARD_ALLOWED_COUNTRIES` | empty = all | Curated allow-list (CSV of ISO codes) |
| `GIFT_CARD_ALLOWED_PRODUCT_IDS` | empty = all | Curated allow-list (CSV of Sogo ids) |
| `GIFT_CARD_MAX_PER_TX_NGN` | `200000` **(mine)** | Velocity |
| `GIFT_CARD_DAILY_LIMIT_NGN` | `300000` **(mine)** | Velocity, rolling 24 h, counts pending/processing/success |
| `GIFT_CARD_DAILY_MAX_COUNT` | `5` **(mine)** | Velocity, rolling 24 h |
| `GIFT_CARD_MIN_ACCOUNT_AGE_HOURS` | `24` **(mine)** | New-account cooling period |

Quantity is 1 to 5 **(mine; Sogo allows 10)**. Fake client in dev/test when keys are missing
or `FORCE_FAKE_PROVIDERS`, following `vtpass/factory.py`, and never outside fake-eligible envs.

### 5.3 Pricing

`unit = exact_unit_price_ngn` from calculate; `cost = unit * qty`;
`fee = ceil_kobo(cost * MARKUP / 100)`; `total = cost + fee`. Quotes are cached 60 s in Redis
(`sogo:calc:{product}:{amount}:{qty}`); the **purchase always calls calculate live** and raises
the existing `PriceChanged` (409 `PRICE_CHANGED`) if `total != expected_amount`. Sogo's own
`expected_amount_ngn` check then protects the gap between our calculate and their buy.

### 5.4 Endpoints (all under `require_service_enabled("gift_card")`)

| Method, path | Purpose |
|---|---|
| `GET /bills/gift-cards/countries` | Countries (allow-listed), Redis 10 min |
| `GET /bills/gift-cards/products?country_code=&search=` | Normalised brands with denominations (fixed list or min/max), currency, logo, redeem text; allow-listed; Redis 10 min |
| `POST /bills/gift-cards/quote {product_id, amount, quantity}` | `{unit_price_ngn, cost_ngn, fee, total, currency, face_amount, quantity}`; validates amount against the product |
| `POST /bills/gift-cards {product_id, amount, quantity, expected_amount}` | Purchase: `Idempotency-Key` + `X-Pin-Token` required, same handler shape as `/bills/education`; response `{reference, status, amount, quantity}` (never codes, since it is cached) |

Codes reach the app through the existing `GET /transactions/{reference}` detail
(`meta.delivered_items`), like WAEC. The list endpoint already strips them.

### 5.5 Purchase (`BillService.purchase_gift_card`)

1. Flag, velocity checks (`GIFT_CARD_LIMIT` 422 with `details.reason`), product lookup
   (allow-list, amount within denominations), live calculate, price check. All before a tx row.
2. `_execute_bill(tx_type=gift_card, amount=total, fee=fee, meta, provider_fn)`: tx `pending`,
   spend-lock check, wallet debit under `FOR UPDATE`, `processing`, then `provider_fn`.
3. `provider_fn` stores `sogo_idempotency_key` (before the call) and posts the buy:
   - 201 → stays `processing`, store `sogo_reference`; webhook or reconcile finishes it.
   - 422/400/403/404 with a Sogo error body that proves no transaction was created
     (`insufficient_funds`, `validation_failed`, price too high, out of stock, KYB) →
     `ProviderPermanentFailure` → refund row now. `insufficient_funds` also logs an ERROR
     (our Sogo float is empty).
   - 409 `idempotency_request_in_progress`, 429, 5xx, timeouts, non-JSON →
     `ProviderTemporaryFailure` → hold `processing`, reconcile owns it.
4. Reuses the 30/min limiter, the idempotency sentinel and its replay.

### 5.6 Completion and codes

- Sogo `completed` (webhook, reconcile or admin requery) → `apply_gift_card_result`: under the
  tx lock, transition to `success`, set `codes_status=pending`, then fetch codes. The money is
  settled at Sogo, so the tx is a success even if the code fetch has to wait **(mine)**.
- Code fetch (`GET /transactions/{sogo_reference}`) runs in a Celery task, not in the webhook
  (15 s budget). Parsed items are written once, under the tx lock; `codes_status=delivered`;
  then the push "Your gift card is ready. Open the app to see it." (no code in push or email).
- A sweep retries `codes_status=pending` txs every 2 min (respecting Sogo's 10 s poll rule);
  after 24 h it sets `codes_status=ops_review` and `meta.needs_ops_review` with an ERROR log.
- In sandbox the fetch is always 404, so staging purchases end `success` with codes pending.
  The app shows "Your code is on its way" for that state.

### 5.7 Failure and refund (refund-as-row, never while unclear)

- `failed`, `refunded`, `cancelled` from Sogo while our tx is not final → transition to
  `failed`, `create_refund` (idempotent on the original reference), wallet credit, failure push.
- Any of those after our tx is `success` → no automatic money movement; `needs_ops_review`
  + ERROR (the user may already hold the code).
- Reconcile (`reconcile_gift_cards`, beat every 2 min, separate from the VTPass sweep; gift
  cards are NOT added to `REFUNDABLE_ON_FAILURE`):
  - Look up by `sogo_reference` when known, else by idempotency key.
  - Final status → apply as above. `processing` → hold.
  - **A 404 alone never refunds** (lead's ruling 2026-11-27, from the #43 lesson that unclear
    states refunded purchases that later delivered). 404 **after an acknowledgement**
    (`sogo_reference` stored or a webhook seen) → hold; sandbox always 404s, and webhook state
    wins. 404 **with no acknowledgement** and the tx older than 30 min → **replay**
    `POST /gift-cards/buy` with the SAME Idempotency-Key and the same body (rebuilt from
    `meta`):
    - 201 or `Idempotency-Replayed: true` or any transaction body → Sogo has it: store the
      reference, mark acknowledged, hold and keep polling. (If Sogo had never received the
      first call, the replay places the order now, which is correct: the user has paid.)
    - A definitive Sogo error proving no order exists or can exist (`insufficient_funds`,
      `validation_failed`, price above `expected_amount_ngn`, out of stock, invalid product)
      → refund.
    - Temporary errors (5xx, timeout, 409 in progress, 429) → hold; count replays in
      `meta.sogo_replay_attempts`; after 5 replays or 6 h → `needs_ops_review`, no refund.
  - Temporary errors hold; after 6 h `needs_ops_review` + ERROR, no refund (same as VTPass).

### 5.8 Webhook `POST /webhooks/sogo`

Verify `X-Sogo-Signature-256` with `hmac.compare_digest` over the raw body (401 bad, 500 when
the secret is unset); dedupe on the event `id` through `webhook_events`; store the body
scrubbed; find the tx by `data.idempotency_key` (fallback `data.reference`); lock it; apply.
Unknown reference → 200 `unknown_reference`; `ping` → 200. Code fetch is enqueued, so the
handler returns well inside 15 s.

### 5.9 Secrets and admin

- `mask_tx_meta` masks `value`, `pin` and `url` on every delivered item; Sentry already redacts
  `delivered_items`/`pin`; Sogo bodies are scrubbed of `gift_card_codes` before storage; client
  logs never include response bodies of the transaction fetch.
- Admin requery routes `gift_card` to the Sogo path. Marketing admin gets a "Gift card" label
  if it maps tx types.
- Codes are stored in `tx.meta` in the same way as WAEC PINs today. Encryption at rest is a
  follow-up for all delivered items, not just gift cards **(mine)**.

## 6. Mobile design

- **Tile:** `kGiftCardEntry` (`id 'gift_card'`, `serviceFlag 'gift_card'`, `isNew`, route
  `Routes.giftCards`) placed in the group that holds Weysure (currently `SHOPPING`), before
  Weysure, by putting it in that group's entry list (no lookup by label). Add `'gift_card'` to
  `kShippedServiceIds`. Hidden when the server flag is off.
- **Brand page:** country selector (sheet with search, flag/name), search field, brand grid
  (logo, name) from `/bills/gift-cards/products`; shimmer and `ErrorRetryView`.
- **Brand detail:** region shown at the top, denomination chips (`BillChipGrid`) for fixed lists
  or `AmountInput` for ranges, quantity stepper 1 to 5, live quote (debounced) showing "You pay".
- **Confirm:** a full-width sheet that repeats brand, **region in large text with "Only works in
  <country>"**, face value, quantity, naira total, a note that gift cards cannot be refunded once
  delivered, and a checkbox the user must tick before "Pay". Then `showPaymentSheet` (PIN or
  biometrics, reusing the 5-minute token) with `PaymentSummary.giftCard`.
- **Status page:** polls the transaction like `EducationStatusPage`; states ready (codes),
  on its way (`success` with `codes_status=pending`), still processing, failed and refunded.
- **Reveal:** `DeliveredItemsList` gains the `gift_card` kind (code, card number, PIN, claim
  link, each with Copy), plus "How to redeem" from `meta.redeem_instructions`. Shown on the
  status page and transaction detail. Never on the shareable receipt or list state.
- **History:** `TxDisplay.title` = "<Brand> gift card"; icon `card_giftcard`; included in the
  Bills filter; not in pay-again.
- `'/bills/gift-cards'` added to `kMoneyPathSuffixes` (the purchase only).
- Design-system components only, full-width sheets, no em or en dashes in copy.

## 7. Verification plan

- Backend unit and API tests for the touched files only (CI runs the suite).
- Live captures against the local app with Sogo sandbox keys: countries, products, quote,
  purchase 201, webhooks for completed (1234) and refunded (0000), 9999 processing. Code
  retrieval is unit tested only and labelled "not verified live" in the FE guide.
- Mobile widget tests for the new pages and the catalog placement; `flutter analyze` baseline.

## 8. Open questions (for Adebayo through the lead)

1. Sogo sandbox key and webhook secret (blocks live captures).
2. Velocity defaults in 5.2 and the 24 h new-account cooling period.
3. Card-funded purchase (top up then auto-resume) is left out of v1; wallet only.
4. Markup percent once Sogo shares its margins (env, default 0).
