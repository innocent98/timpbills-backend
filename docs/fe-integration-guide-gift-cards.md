# FE Integration Guide: gift cards (Sogo)

Status: **merged to `develop` and live on staging with the real Sogo sandbox (flag on in staging only).** Two sets of captures back this guide: the original app captures against a FAKE Sogo (2026-11-27, `docs/captures/gift-cards/`, cited `[NN]`), and **real Sogo sandbox captures against staging (2026-11-30, `docs/captures/gift-cards-sandbox/`, cited `[S-NN]`)**. Where they differ, the `[S-NN]` sandbox capture wins: see "Real Sogo sandbox on staging" first.

> Trust levels, read first.
> 1. **App capture (fake Sogo)**: our routes, envelopes, error bodies and `meta` shapes, from the running app (uvicorn, scratch Postgres and Redis, `FORCE_FAKE_PROVIDERS`). Files: `docs/captures/gift-cards/NN-name.json`, referenced as `[NN]`. **These are not Sogo sandbox or live captures.** No Sogo keys exist. Catalogue content (countries, products, rates, brands) is the fake's; the real catalogue will differ.
> 2. **Webhook capture**: the Sogo webhook was posted to the running app with a body shaped like Sogo's documented event and signed with a scratch secret. Our handler's behaviour is real; Sogo's real payloads are not captured.
> 3. **Sogo sandbox capture `[S-NN]`**: the deployed staging API (`https://staging-api.timpbills.com/api/v1`) talking to the real Sogo sandbox, with a real staging test account, 2026-11-30. Request bodies and response bodies are copied verbatim; the access token and `X-Pin-Token` are replaced by placeholders in the files. `[S-16]` is trimmed to the gift card row. `[S-23]` is Sogo's real webhook body as stored in the staging DB.
> 4. **NOT captured**: marked inline, with where the claim comes from. The big one: **code delivery (`delivered_items` populated) was never exercised live.** See "Code delivery".
>
> Placeholders: tokens, PINs, signatures, JWTs and every gift card code field are replaced (for example `PLACEHOLDER-GIFTCARD-CODE-0001`); the test user is `user@example.com` / `+2340000000000`. The fake Sogo references (`SBXGC...`) and idempotency keys are fake values and safe.

## Real Sogo sandbox on staging (2026-11-30) [S-01]..[S-32]
Read this section first: it corrects the fake-Sogo sections below where they differ.

**Catalogue is real and large.** `GET /bills/gift-cards/countries` returned 153 countries, now with flags [S-02]:
```json
[{"code":"AF","name":"Afghanistan","flag_url":"https://s3.amazonaws.com/rld-flags/af.svg"},{"code":"AL","name":"Albania","flag_url":"https://s3.amazonaws.com/rld-flags/al.svg"}]
```
`GET /bills/gift-cards/products?country_code=US` returned 84 products (46 fixed, 38 range) [S-03]. A fixed one and a range one, verbatim:
```json
{"id":1,"name":"1-800-PetSupplies","brand":"1-800-PetSupplies","country_code":"US","currency":"USD","logo_url":"https://sogo.africa/api/gift-cards/image/e405dfd6-d2fa-4fee-83e7-83aa5b013e42.png","denomination_type":"fixed","fixed_amounts":["25.00","50.00"],"min_amount":null,"max_amount":null,"redeem_instructions":"This card is redeemable for merchandise on www.1-800-petsupplies.com"}
{"id":18272,"name":"ASOS US","brand":"ASOS","country_code":"US","currency":"USD","logo_url":"https://sogo.africa/api/gift-cards/image/3224fc13-bc96-486b-a354-c53ded219d3d.png","denomination_type":"range","fixed_amounts":[],"min_amount":"5.00","max_amount":"100.00","redeem_instructions":"Enter this URL to redeem your gift card https://my.asos.com/my-account/gift-cards-and-vouchers/add/card"}
```
* Real products have a `logo_url` and `redeem_instructions` (the fake had `null`s). Still handle `null`.
* `fixed_amounts` can be long: Apple US (`id` 21) has 35 values from `"2.00"` to `"100.00"` [S-03]. Do not render them as one row of chips; use a wrapping grid or a picker.
* `search=amazon` [S-04] returned only `Amazon US` (`id` 5, range `5.00` to `100.00`).
* Names are Sogo's and can be untidy, for example `"American Express® Virtual Reward Card (12 Month Expiration) US US"`. Show `brand` as the title and `name` as the subtitle, and let long names wrap.

**The naira price is not a fixed rate per dollar: it depends on the product AND the amount.** Captured quotes fit `amount x 1560.45 + a product fee or discount`: Amazon US $10 `"15604.50"` (no fee); Amex 6 month $10 `"17149.50"`, $20 `"32754.00"`, $47.29 `"75338.68"` (each exactly ₦1,560.45 per dollar plus ₦1,545) [S-27]; Amex 12 month $10 `"15450.00"`, $20 `"30900.00"` (1% under) [S-25]; ASOS US $10 `"16995.00"`. Sogo does not publish this formula and it can change. **Never compute or extrapolate the naira price on the device; quote every amount and quantity change and show the quote's `total`.** [S-05] verbatim:
```json
{"success":true,"data":{"unit_price_ngn":"15604.50","cost_ngn":"15604.50","fee":"0.00","total":"15604.50","quantity":1,"amount":"10.00","currency":"USD"},"error":null,"request_id":"6d66e01339634b28b0c630490263e334"}
```
Fixed Apple US, `amount "25"`, `quantity 2` [S-06]: `unit_price_ngn "39976.88"`, `total "79953.76"`. Quote errors [S-07]..[S-10] match the table below exactly, except that the out-of-range message is different from the not-a-denomination one:

| Case | HTTP | `error.code` | `error.message` (verbatim) | Capture |
|---|---|---|---|---|
| Amount not one of `fixed_amounts` | 422 | `INVALID_GIFT_CARD_AMOUNT` | `This amount is not available for this gift card.` | [S-07] |
| Amount outside `min_amount`..`max_amount` | 422 | `INVALID_GIFT_CARD_AMOUNT` | `This amount is outside the range for this gift card.` | [S-08] |
| Unknown product | 400 | `UNKNOWN_GIFT_CARD_PRODUCT` | `unknown gift card product 999999` | [S-09] |
| Quantity 6 | 422 | `VALIDATION_ERROR` | `Validation failed` (`details[0].msg`: `Value error, quantity must be at most 5`) | [S-10] |

**Purchase, real end to end.** Request [S-12] (`Idempotency-Key` and `X-Pin-Token` headers):
```json
{"product_id":20563,"country_code":"US","amount":"25.89","quantity":1,"expected_amount":"40000.05"}
```
Response, HTTP 200:
```json
{"success":true,"data":{"reference":"202611300002TMPfc201eKMZ9FVZ7XF","status":"processing","amount":"40000.05","quantity":1},"error":null,"request_id":"8bc920792eb14e628e8d6f142cb46ee5"}
```
* **Sogo's webhook arrived about 1.5 seconds later** (Sogo `created_at` 23:02:29, our webhook row 23:02:30.8 UTC). The very first `GET /transactions/{reference}` after the buy already showed `success` [S-14]. Do not show a long "buying" screen as if it were normal; poll quickly at first (see cadence).
* Replay with the same key and body [S-13] returned the same body with the **same `request_id`** (`8bc920792eb14e628e8d6f142cb46ee5`), confirming the replay trap below.

Transaction after Sogo's `transaction.completed` webhook [S-15], verbatim:
```json
{"success":true,"data":{"reference":"202611300002TMPfc201eKMZ9FVZ7XF","type":"gift_card","status":"success","amount":"40000.05","fee":"0.00","currency":"NGN","created_at":"2026-11-29T23:02:29.246296Z","meta":{"brand":"American Express","currency":"USD","logo_url":"https://sogo.africa/api/gift-cards/image/8ef7d7d4-871b-4c51-9eec-90ebadb8661d.png","provider":"sogo","quantity":1,"product_id":20563,"service_id":"gift_card","face_amount":"25.89","sogo_status":"completed","codes_status":"pending","country_code":"US","country_name":"United States","product_name":"American Express® Virtual Reward Card (12 Month Expiration) US US","sogo_reference":"SBX7F7TIN0FVL8P","unit_price_ngn":"40000.05","sogo_acknowledged":true,"redeem_instructions":"To redeem, use virtually anywhere American Express Cards are accepted  (for mobile payment and/or digital wallet services) In the United States, U.S. Virgin Islands and Puerto Rico.","sogo_idempotency_key":"a8ae42dd-2e84-5422-a3c0-06be7db23c63"}},"error":null,"request_id":"f5027d70f28c49bdb0407b7f5aea6fff"}
```
`codes_status` stayed `"pending"` for the whole capture (polled every 15 seconds for 2 minutes). **In the sandbox it can never become `delivered`:** Sogo's real webhook [S-23] carries no codes (only status, amount, reference, idempotency key), and codes come only from Sogo's `GET /transactions/{reference}`, which Sogo documents as "always returns 404 in sandbox". So on staging every successful purchase shows "Your code is on its way" and then `ops_review` after 24 hours. **The `delivered` state and the `delivered_items` shape can only be verified on the first live purchase.**

Purchase errors, real [S-18]..[S-22]:

| Case | HTTP | `error.code`: `message` (verbatim) | `details` | Capture |
|---|---|---|---|---|
| Wallet too low | 402 | `INSUFFICIENT_BALANCE`: `Wallet balance is not enough for this purchase` | `null` | [S-18] |
| `expected_amount` differs from the live price | 409 | `PRICE_CHANGED`: `The price has changed. Please review the new price.` | `{"current_amount": "7802.25"}` | [S-19] |
| No `X-Pin-Token` | 401 | `PIN_TOKEN_REQUIRED`: `Missing X-Pin-Token` | `null` | [S-20] |
| No `Idempotency-Key` | 400 | `IDEMPOTENCY_KEY_REQUIRED`: `Idempotency-Key header required for this endpoint` | `null` | [S-21] |
| Key reused with a different body | 409 | `IDEMPOTENCY_CONFLICT`: `Idempotency key reused with different request` | `null` | [S-22] |

`INSUFFICIENT_BALANCE` is checked after the price: a stale `expected_amount` gets `PRICE_CHANGED` first even when the wallet is short [S-19].

**Sandbox test outcomes did NOT trigger (for QA, not for the app).** Sogo documents that the sandbox outcome follows the last 4 digits of `expected_amount_ngn` (`0000` refunded, `9999` stays processing, else completed). Three real purchases all **completed**, and Sogo's webhooks [S-32] show it received exactly the amounts we sent:

| Purchase | `expected_amount_ngn` Sogo received | Documented outcome under some reading of "last 4 digits" | Actual | Capture |
|---|---|---|---|---|
| Amex 12 month $25.89 x 1 | `40000.05` | refunded if the whole-naira part counts (`0000`) | completed | [S-12], [S-15] |
| Amex 12 month $20 x 1 | `30900` | refunded if kobo counts (`3090000`) | completed | [S-26], [S-30] |
| Amex 6 month $19.41 x 3 | `95499.99` | stays processing if the written digits count (`…9999`) | completed | [S-28], [S-29] |

Each reading predicts a non-completed outcome for at least one row, so the sandbox did not apply its simulation to these buys. **The refund and stays-processing paths are therefore NOT verified against Sogo**; they rest on the fake-Sogo webhook captures below ([29]..[31]). Asked of Sogo (see SOP follow-ups). Quantity 3 [S-28] returned `"quantity": 3` and a single transaction for the whole cart.

## What the feature is
Users buy a foreign gift card (Amazon US, Steam, and so on) with their naira wallet. The user picks a country, a brand, and a face value (in the card's currency); the app shows the naira price; the user confirms with their PIN. The purchase is **asynchronous**: the buy call returns `processing`, and the transaction later becomes `success` (card bought) or `failed` (money refunded). After `success`, the code arrives a little later on the same transaction.

Hidden until the server enables it. Cards are region locked: a US card only works for a US account of the merchant.

## Auth and common rules [app capture (fake Sogo)]
* `Authorization: Bearer <access token>` on every route. `POST /bills/gift-cards` also needs `X-Pin-Token` (from `POST /auth/pin/verify`, valid 5 minutes) and a unique `Idempotency-Key`. All GETs and `POST /bills/gift-cards/quote` need neither.
* **Success envelope**: `{"success": true, "data": {...}, "error": null, "request_id": "..."}`.
* **Error envelope**: `{"success": false, "data": null, "error": {"code", "message", "details"}, "request_id": "..."}`.
* **Trap: `error.details` is always present.** `null` when empty, an object for `PRICE_CHANGED` and `GIFT_CARD_LIMIT`, a **list** for `VALIDATION_ERROR`.
* **Trap: a replay returns the first response byte for byte, including `request_id`** [12], [13]. It also returns the first `status` (`processing`) even if the transaction has since succeeded: always read the transaction, not the replay.

## Availability: `GET /bills/services` [01], [03]
Off:
```json
{"success": true, "data": {"enabled": []}, "error": null, "request_id": "0de3a435e24642bbb6e36840f93150b6"}
```
On:
```json
{"success": true, "data": {"enabled": ["gift_card"]}, "error": null, "request_id": "2b19c086df3742178a20222f199bb953"}
```
Show the gift card tile only when `gift_card` is present. With the flag off, every gift card route returns [02]:
```json
{"success": false, "data": null, "error": {"code": "SERVICE_UNAVAILABLE", "message": "This service is not available right now", "details": null}, "request_id": "e25e8e58017a4f28879cda394d1ae67a"}
```
(HTTP 503.) Flags are read at server start.

## Catalogue
### `GET /bills/gift-cards/countries` [04]
```json
{"success": true, "data": {"countries": [
  {"code": "US", "name": "United States", "flag_url": null},
  {"code": "GB", "name": "United Kingdom", "flag_url": null}]}, "error": null, "request_id": "e87ee5739da241738e7a964eb34b7efd"}
```
`flag_url` may be `null`: show a local fallback.

### `GET /bills/gift-cards/products?country_code=US[&search=ama]` [05], [06]
`country_code` is required, 2 letters. `search` is optional, max 50 characters. [05] returned two products; one shown (the range one, [05]):
```json
{"id": 18271, "name": "Steam US Gift Card", "brand": "Steam", "country_code": "US", "currency": "USD", "logo_url": null,
 "denomination_type": "range", "fixed_amounts": [], "min_amount": "5.00", "max_amount": "500.00", "redeem_instructions": null}
```
and the fixed one:
```json
{"id": 18270, "name": "Amazon US Gift Card", "brand": "Amazon", "country_code": "US", "currency": "USD", "logo_url": null,
 "denomination_type": "fixed", "fixed_amounts": ["10.00", "25.00", "50.00", "100.00"], "min_amount": null, "max_amount": null,
 "redeem_instructions": "Redeem at amazon.com/redeem"}
```
* `denomination_type: "fixed"`: render `fixed_amounts` as chips; `min_amount` and `max_amount` are `null`.
* `denomination_type: "range"`: render an amount field bounded by `min_amount` and `max_amount`; `fixed_amounts` is `[]` (empty list, not `null`).
* All money fields are **strings** with 2 decimals. `redeem_instructions` and `logo_url` can be `null`.

## Quote: `POST /bills/gift-cards/quote`
Request `{"product_id": 18270, "country_code": "US", "amount": "25", "quantity": 1}`. Response [07]:
```json
{"success": true, "data": {"unit_price_ngn": "40850.00", "cost_ngn": "40850.00", "fee": "0.00", "total": "40850.00", "quantity": 1, "amount": "25.00", "currency": "USD"}, "error": null, "request_id": "50d3dcc7fb5742d0ab0209d1891aee50"}
```
Range product, `amount: "50"`, `quantity: 2` [08]: `unit_price_ngn "81700.00"`, `cost_ngn "163400.00"`, `fee "0.00"`, `total "163400.00"`.
* Here `amount` is the **face value in the card currency** (`currency`), and `total` is the **naira** to be debited. Do not mix them.
* The `fee` is `"0.00"` in the capture because the scratch server has no markup configured; do not hard code zero.
* `amount` may be sent as `"25"` or `"25.00"`; the response always has 2 decimals.

Quote errors:
| Case | HTTP | `error.code` | `error.message` (verbatim) | Capture |
|---|---|---|---|---|
| Amount not a fixed denomination, or outside range | 422 | `INVALID_GIFT_CARD_AMOUNT` | `This amount is not available for this gift card.` | [09] |
| Unknown product | 400 | `UNKNOWN_GIFT_CARD_PRODUCT` | `unknown gift card product 999999` | [10] |
| Quantity above 5 | 422 | `VALIDATION_ERROR` | `Validation failed`, `details` is a list, its `msg` is `Value error, quantity must be at most 5` | [11] |

Trap: the `UNKNOWN_GIFT_CARD_PRODUCT` message contains a raw product id; do not show it. Use your own copy keyed on `code`.

## Purchase: `POST /bills/gift-cards`
Headers: `Authorization`, `X-Pin-Token`, `Idempotency-Key` (new per user attempt; reuse it only to retry the same attempt). Request [12]:
```json
{"product_id": 18270, "country_code": "US", "amount": "25", "quantity": 1, "expected_amount": "40850.00"}
```
`expected_amount` is the quote `total`. Response [12], HTTP 200:
```json
{"success": true, "data": {"reference": "202611271805TMPc9e5e1C69AY5RXCP", "status": "processing", "amount": "40850.00", "quantity": 1}, "error": null, "request_id": "ff281d7463994900a7f832742b82b5e9"}
```
* **The response never carries codes.** Status is `processing` (HTTP 200, not 202).
* Replay with the same key and body [13] returns the identical body, same `request_id`.

Purchase errors:
| Case | HTTP | `error.code` and `message` (verbatim) | `details` | Capture |
|---|---|---|---|---|
| Same key, different body | 409 | `IDEMPOTENCY_CONFLICT`: `Idempotency key reused with different request` | `null` | [14] |
| Price moved | 409 | `PRICE_CHANGED`: `The price has changed. Please review the new price.` | `{"current_amount": "40850.00"}` | [15] |
| No `X-Pin-Token` | 401 | `PIN_TOKEN_REQUIRED`: `Missing X-Pin-Token` | `null` | [16] |
| Unknown product | 400 | `UNKNOWN_GIFT_CARD_PRODUCT`: `unknown gift card product 999999` | `null` | [17] |
| Bad amount | 422 | `INVALID_GIFT_CARD_AMOUNT`: `This amount is not available for this gift card.` | `null` | [18] |
| Limit, daily count | 422 | `GIFT_CARD_LIMIT`: `This purchase is above your gift card limit.` | `{"reason": "daily_count"}` | [33] |
| Limit, account too new | 422 | `GIFT_CARD_LIMIT` (same message) | `{"reason": "account_age"}` | [34] |
| Limit, per transaction | 422 | `GIFT_CARD_LIMIT` (same message) | `{"reason": "per_tx"}` | [35] |

`PRICE_CHANGED`: re-show the price from `details.current_amount` and make the user confirm again; use a new `Idempotency-Key` for the new attempt.

`GIFT_CARD_LIMIT` `reason` values: `per_tx`, `daily_amount`, `daily_count`, `account_age`. `daily_amount` was not captured (it comes from the same code path, `app/services/gift_card_service.py` `check_velocity`); the other three were. The server limits for [33] and [35] were lowered by environment variables to reach them; the production defaults are in `app/core/config.py` (`GIFT_CARD_*`).

NOT captured, from code (`app/api/v1/endpoints/gift_cards.py`): 
* `409 GIFT_CARD_PURCHASE_IN_PROGRESS` (`Another gift card purchase is in progress. Try again in a moment.`): a second purchase while one is being created.
* `409 TX_IN_FLIGHT`: same key retried while the first is still processing (shape as in the new-services guide).
* `423 WALLET_SPEND_LOCKED`. (`402 INSUFFICIENT_BALANCE` is now captured: [S-18].)
* `503 GIFT_CARD_PROVIDER_UNAVAILABLE` (`Gift cards are temporarily unavailable. Try again shortly.`): Sogo catalogue or price lookup failed; no money moved.

## Transaction: `GET /transactions/{reference}`
### While `processing` [19]
```json
{"success": true, "data": {"reference": "202611271805TMPc9e5e1C69AY5RXCP", "type": "gift_card", "status": "processing", "amount": "40850.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-11-27T17:05:54.610556Z",
 "meta": {"brand": "Amazon", "currency": "USD", "logo_url": null, "provider": "sogo", "quantity": 1, "product_id": 18270, "service_id": "gift_card", "face_amount": "25.00", "sogo_status": "processing", "country_code": "US", "country_name": "United States", "product_name": "Amazon US Gift Card", "sogo_reference": "SBXGCHEK9VQH9", "unit_price_ngn": "40850.00", "sogo_acknowledged": true, "redeem_instructions": "Redeem at amazon.com/redeem", "sogo_idempotency_key": "8fb95a39-e422-57f7-ac78-805ab6b569b5"}},
 "error": null, "request_id": "974bee5b31034f7abaf88d670a054f3e"}
```
Display fields: `meta.brand`, `meta.product_name`, `meta.face_amount` with `meta.currency`, `meta.quantity`, `meta.country_name`, `meta.redeem_instructions`, `meta.logo_url`. Ignore the `sogo_*` fields.

### After `success` [25] (fake webhook `transaction.completed`)
Same body with `"status": "success"`, and in `meta`: `"sogo_status": "completed"` and `"codes_status": "pending"`. **There is no `delivered_items` key** at this point.

### After `failed` [30] (fake webhook `transaction.failed`)
`"status": "failed"` and in `meta`: `"sogo_status": "failed"`, `"refunded_amount": "16340.00"`, `"refund_reference": "202611271805TMPRc9e5e1G2WXVFAQDW"`. There is **no** `codes_status` key.

### The refund is its own transaction [31]
```json
{"success": true, "data": {"reference": "202611271805TMPRc9e5e1G2WXVFAQDW", "type": "refund", "status": "success", "amount": "16340.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-11-27T17:05:55.186471Z", "meta": {"original_type": "gift_card", "original_reference": "202611271805TMPc9e5e1WGKHHEPD3Y"}}, "error": null, "request_id": "01ffddfa309144659fc38c5b172393c3"}
```
The original stays `failed` (it is not rewritten to a "refunded" status). The user's money is back as this `type: "refund"` row.

### List `GET /transactions` [32]
Gift card and refund rows both appear in `items`. The list rows carry the same `meta` as the detail, except that `delivered_items` is stripped from the list (by `without_delivered_items`; no row in [32] had codes, so the stripping itself was not observed). Always fetch the detail to show codes.

## Code delivery [NOT captured live]
The `meta.delivered_items` list and `codes_status: "delivered"` were **never produced in any capture**. Two reasons: (1) the fake Sogo client in the server process cannot be primed with codes from outside, and (2) the real Sogo sandbox `GET` returns 404 for a transaction, so no real shape exists. After the completed webhook the app enqueues a Celery code fetch; no worker ran during capture, so [25] stays at `codes_status: "pending"`.

The item shape below is **from unit tests, not a capture** (`tests/services/test_delivered_items.py`, `parse_gift_card_codes`; Sogo's real field names are unconfirmed and the parser accepts several spellings):
```json
{"kind": "gift_card", "value": "ABCD-1234", "serial": "SER1", "pin": "9911", "url": "https://claim.example/x", "expires_at": "2027-01-01"}
```
(Test values, not real codes.) Rules from the code:
* `kind` is always `"gift_card"`. `value` can be `null` when only `url` was given. A bare string from Sogo becomes `{"kind": "gift_card", "value": "..."}` with **no other keys** (absent, not null): treat every field except `kind` as optional and absent-or-null.
* One item per card; `quantity: 2` should give 2 items (not verified live).
* `codes_status` values: `pending` (success, codes not stored yet), `delivered` (`delivered_items` present), `ops_review` (still pending after 24 hours; support will resolve it). Before a webhook completes it the key is **absent**, not `null`.
* The user also gets a push when codes arrive; the push never contains the code.

## State machine and polling [from code and tests, plus [19], [25], [30]]
| `status` | `meta.codes_status` | What the FE shows |
|---|---|---|
| `processing` | absent | "Buying your gift card". Poll. |
| `success` | `pending` | "Purchase complete. Your code is on its way." Keep polling gently; also react to the push. |
| `success` | `delivered` | Show the code(s) with copy buttons and `redeem_instructions`. |
| `success` | `ops_review` | "We are looking into your code. Contact support." Stop polling. |
| `failed` | absent | "Purchase failed. Your money was refunded." Show `meta.refund_reference` and `meta.refunded_amount`. |

Suggested cadence (not measured): `processing` every 3 seconds for the first minute, then every 15 seconds, and stop the foreground poll after 10 minutes with "We will notify you"; the push and the transaction list carry on. `success` with `pending`: every 10 seconds for 2 minutes, then rely on the push. Sogo can take minutes to complete; do not treat a long `processing` as failure and do not let the user buy again with a new key.

If the purchase request times out or the response is lost, **retry with the same `Idempotency-Key`**; a second key creates a second purchase.

Other Sogo outcomes (`transaction.refunded`, `transaction.cancelled`) go through the same refund path as `failed`; not captured, from code (`app/api/v1/endpoints/webhooks.py`).

## Sogo webhook (backend only; the FE does not call it)
`POST /api/v1/webhooks/sogo`, header `X-Sogo-Signature-256: sha256=<hex HMAC-SHA256 of the raw body>`. Captured against the running app with a scratch secret and a body shaped like Sogo's documented event (the real Sogo payload was not captured):
| Case | Capture | HTTP and body |
|---|---|---|
| Bad signature | [20] | 401 `INVALID_SIGNATURE`: `Bad or missing X-Sogo-Signature-256 header` |
| Missing signature | [21] | 401, same body |
| `ping` | [22] | 200 `{"ok": true, "ping": true}` |
| `transaction.completed` | [23] | 200 `{"ok": true, "outcome": "completed"}` |
| Same event id again | [24] | 200 `{"ok": true, "deduped": true}` |
| Unknown reference | [26] | 200 `{"ok": true, "note": "unknown_reference"}` |
| `transaction.failed` | [29] | 200 `{"ok": true, "outcome": "refunded"}` |

The transaction is found by `data.idempotency_key` first (our `meta.sogo_idempotency_key`), then `data.reference` (our `meta.sogo_reference`).

## Field-nesting traps
* **`reference` vs `meta.sogo_reference`**: `data.reference` is OUR transaction reference (`202611...`); `meta.sogo_reference` is Sogo's (`SBXGC...`). Only ever use ours for `GET /transactions/{reference}`.
* **Money is always a string** with 2 decimals (`"40850.00"`), in the quote, purchase, `details.current_amount`, transaction and `meta`. `quantity` and `product_id` are numbers.
* **`amount` means different things**: in quote and purchase requests it is the face value in the card currency; `expected_amount` is naira; in the purchase response and on the transaction, `amount` is the naira debited (`currency: "NGN"` at the top level, `meta.currency: "USD"` is the card currency).
* **The refund is a separate transaction** (`type: "refund"`), and the original `gift_card` row stays `failed` with `meta.refund_reference`. Do not look for a `refunded` status.
* **Absent vs null**: `meta.codes_status` and `meta.delivered_items` are absent until set (not `null`). `meta.logo_url`, `flag_url` and `redeem_instructions` are present and `null` when unknown. `fixed_amounts` is `[]` for range products.
* `error.details` type varies (null, object, list).

## UX consequences to surface
* **Region locked**: show the country on the product and in confirmation ("Amazon US, works with a US Amazon account"). Show `redeem_instructions` when present.
* **Non-refundable once delivered**: once the card is bought (`success`) there is no refund path; say so on the confirm screen before the PIN. Refunds only happen automatically when the purchase `failed`.
* **Code is not instant**: after `success` with `pending`, say "Your code is on its way", never show an empty code box. Do not mark the purchase as failed.
* **Limits**: map `GIFT_CARD_LIMIT` by `details.reason`. Suggested copy: `account_age` "Gift cards open 24 hours after you join" (the hours come from server config, so say "a short while" if unsure); `daily_count` and `daily_amount` "You have reached today's gift card limit. Try again tomorrow."; `per_tx` "This card is above the per purchase limit. Choose a lower amount."
* **Price can change** between quote and purchase: always send `expected_amount` and handle `PRICE_CHANGED` with a re-confirm.
* **No second purchase on a slow `processing`**: disable the buy button for the same cart and keep the same idempotency key on retry.
* Codes are secrets: show them only on the transaction detail screen, mask by default with a reveal control, never log them or put them in analytics, and do not cache them in plain storage.
* No dashes in any user-facing copy.

## Verification table
A = app capture with FAKE Sogo; W = signed webhook posted to the running app; **S = staging with the real Sogo sandbox, 2026-11-30**; N = NOT verified live (source named).

| Behaviour | Status |
|---|---|
| `GET /bills/services` off and on, 503 `SERVICE_UNAVAILABLE` with flag off | A [01]-[03] |
| Countries, products (fixed, range, search) | A [04]-[06]; catalogue content is the fake's |
| Quote fixed, range, invalid amount, unknown product, quantity 6 | A [07]-[11] |
| Purchase `processing`, replay, idempotency conflict, `PRICE_CHANGED`, missing PIN token, unknown product, invalid amount | A [12]-[18] |
| `GIFT_CARD_LIMIT` reasons `daily_count`, `account_age`, `per_tx` | A [33]-[35] (limits lowered through env for two of them) |
| `GIFT_CARD_LIMIT` reason `daily_amount` | N (code, `check_velocity`) |
| Transaction detail `processing` | A [19] |
| Webhook bad or missing signature, ping, completed, duplicate, unknown reference | W [20]-[24], [26] |
| Transaction `success` with `codes_status: "pending"` | W [25] |
| `transaction.failed`: failed original, `refund_reference`, refund row, list | W [29]-[32] |
| `transaction.refunded`, `transaction.cancelled`, completed-after-failed (ops review) | N (code and tests) |
| Code fetch, `delivered_items` populated, `codes_status: "delivered"`, push | N: no worker ran, Sogo sandbox GET always 404, fake not primable from outside; item shape from `tests/services/test_delivered_items.py` |
| `codes_status: "ops_review"` after 24 hours | N (code, `fetch_pending_gift_card_codes_impl`) |
| Real Sogo catalogue (countries with flags, 84 US products, logos, redeem text), search | **S [S-02]..[S-04]** (after the parser fix, PR #53) |
| Real quotes (rates per product), quote errors | **S [S-05]..[S-11]** |
| Real purchase `processing`, replay same `request_id`, Sogo webhook to `success` in about 1.5 s | **S [S-12]..[S-15], [S-23]** |
| `INSUFFICIENT_BALANCE`, `PRICE_CHANGED` with `current_amount`, missing PIN token, missing idempotency key, idempotency conflict | **S [S-18]..[S-22]** |
| Real refund and stays-processing outcomes | N: three buys built to trigger them all completed [S-26]..[S-32]; Sogo's sandbox simulation did not apply. Refund path covered only by W [29]-[31] |
| Quantity 3 in one purchase | **S [S-28], [S-29]** (one transaction, `quantity: 3`; codes not deliverable in sandbox) |
| Real `gift_card_codes` field names, `delivered` | N: impossible in sandbox (webhook has no codes [S-23], GET always 404); first live purchase only |
| `GIFT_CARD_PURCHASE_IN_PROGRESS`, `TX_IN_FLIGHT`, `WALLET_SPEND_LOCKED`, `GIFT_CARD_PROVIDER_UNAVAILABLE` | N (code) |
| Polling cadence | N (suggestion, not measured) |
