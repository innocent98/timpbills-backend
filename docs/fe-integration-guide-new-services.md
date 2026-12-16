# FE Integration Guide: new VTPass services (Showmax, WAEC, JAMB, international airtime)

Status: **backend built (Tasks 1 to 8), flags off by default. App-level shapes below are captured from the running app with the FAKE provider, 2026-10-31.** International airtime purchase (Task 9) is not built; it is blocked on one approved real purchase.

> Trust levels, read first. There are three kinds of evidence in this guide and each is labelled:
> 1. **App capture (fake provider)**: our routes, envelopes and error bodies, copied from real HTTP responses of the local app run by `scripts/capture_new_services.py` (uvicorn, scratch Postgres and Redis, `FORCE_FAKE_PROVIDERS`). Files are in `docs/captures/new-services/NN-name.json`, referenced as `[NN]`. **These are not sandbox or live VTPass captures.** The fake provider decides the item values and counts (for example it returns 2 cards for quantity 2; the sandbox returned 3), so item *counts and formats* from the fake are not evidence of VTPass behaviour.
> 2. **Sandbox capture**: VTPass bodies in the last section, verbatim from `docs/captures/vtpass-education/` (sandbox, 2026-10-31).
> 3. **Not captured**: marked inline as "NOT captured" with where the claim comes from (tests or code).
>
> Placeholders: every PIN, token, voucher, serial and JWT in the captures is replaced (for example `PLACEHOLDER-PIN-0001`); the test user's identity is replaced by `user@example.com` and `+2340000000000`. Real values are never committed.
>
> Mobile side of the same contract (retry, idempotency key reuse, pending state after a lost response): `timpbills` repo, `docs/sop/2026-10-31-payment-outcome-idempotency.md`.

## What the features are
* **Showmax**: buy a Showmax voucher for a plan. The voucher is shown to the user after delivery.
* **WAEC**: result checker PINs (`waec`, up to 5 per purchase) and registration tokens (`waec-registration`, 1 per purchase).
* **JAMB**: one UTME PIN per purchase, after verifying the candidate's 10 digit profile code.
* **International airtime**: pick a country and operator, then a fixed product or a flexible amount in the destination currency, and pay in naira. See "International airtime purchase".
All are hidden until the server enables them.

Production note (reported to this task by the lead; **not part of these captures and not re-verified here**): VTPass answers "Service is Not Valid" in production for `showmax`, `jamb` and `waec-registration`. Do not enable those flags until VTPass confirms availability on the live account; `waec` (result checker) is not in that list.

## Auth and common rules [app capture (fake provider)]
* `Authorization: Bearer <access token>` on every route. Money routes (`POST /bills/showmax`, `POST /bills/education`) also need `X-Pin-Token` (from `POST /auth/pin/verify`, valid 5 minutes, `expires_in: 300`) and a unique `Idempotency-Key`. `validate-jamb` and all GETs need neither.
* **Success envelope**: `{"success": true, "data": {...}, "error": null, "request_id": "..."}`.
* **Error envelope**: `{"success": false, "data": null, "error": {"code", "message", "details"}, "request_id": "..."}`.
* **Trap: `error.details` is always present.** It is `null` when there is nothing to add, never a missing key. Its type depends on the error: an object for `PRICE_CHANGED` and `TX_IN_FLIGHT`, a **list** for `VALIDATION_ERROR` (422). Parse defensively.
* **Trap: a replay returns the first response byte for byte, including its `request_id`** [11], [21].

## Availability: `GET /bills/services` [01], [07]
All off:
```json
{"success": true, "data": {"enabled": []}, "error": null, "request_id": "f3b181b3e44742fbae3de113b969986b"}
```
All on:
```json
{"success": true, "data": {"enabled": ["showmax", "waec", "jamb", "international_airtime"]}, "error": null, "request_id": "f8f447886e0740679cfbfb0778af02ae"}
```
Hide a tile unless its id is present. `waec` also covers `waec-registration`. Flags are read at server start, so a change needs a restart.

A disabled service answers **every** route (GET and POST, with or without a valid PIN token) with **503 `SERVICE_UNAVAILABLE`** [02], [03], [04], [05], [06]:
```json
{"success": false, "data": null, "error": {"code": "SERVICE_UNAVAILABLE", "message": "This service is not available right now", "details": null}, "request_id": "4ce4927d84834f44bfb64833eec9530a"}
```
Treat as "hide the tile", not as a retry.

## Showmax [app capture (fake provider)]
`GET /bills/showmax/plans` [08]:
```json
{"success": true, "data": {"service_id": "showmax", "plans": [{"variation_code": "full_3", "name": "Full 3 Months", "price": "8400.00", "validity": "3 months"}, {"variation_code": "sports-only-1", "name": "Sports Only 1 Month", "price": "3200.00", "validity": "1 month"}]}, "error": null, "request_id": "8aacebc546b34bb0951d55c6c0d92471"}
```
`POST /bills/showmax` [09]. Request `{"phone": "08011111111", "variation_code": "full_3", "expected_amount": "8400.00"}`, headers `Authorization`, `X-Pin-Token`, `Idempotency-Key`. Response 200:
```json
{"success": true, "data": {"reference": "202610311632TMP292e1b18YQTPW8GF", "status": "success", "plan_name": "Full 3 Months", "amount": "8400.00"}, "error": null, "request_id": "0eb459daf37f43b6b27e258e09734215"}
```
**No voucher in the response.** `phone` accepts `08..`, `234..`, `+234..` and the server normalises to `08..` [14] (request `+2348011111111` succeeded); anything else is 422 [15].

`GET /transactions/{reference}` [10], the **only** place the owner reads the voucher:
```json
{"success": true, "data": {"reference": "202610311632TMP292e1b18YQTPW8GF", "type": "cable", "status": "success", "amount": "8400.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-10-31T15:32:12.386250Z", "meta": {"phone": "08011111111", "provider": "Showmax", "quantity": 1, "plan_code": "full_3", "plan_name": "Full 3 Months", "service_id": "showmax", "delivered_items": [{"kind": "voucher", "value": "PLACEHOLDER-VOUCHER-0001", "serial": null}], "vtpass_transaction_id": "vtp_202610311632"}}, "error": null, "request_id": "1ed564665b5840e69dfafa7f06438161"}
```
**Trap: a Showmax transaction has `type: "cable"`, not `showmax`.** Tell Showmax apart by `meta.service_id == "showmax"`. `fee` is `"0.00"`: the user paid exactly the plan price.


## Showmax logo (2026-12-14) [app capture (fake provider)]
`GET /bills/cable/providers` now also returns `streaming`, next to `providers` (`docs/captures/service-logos/03-cable-providers.json`, not staging):
```json
"streaming": [
  {"id": "showmax", "name": "ShowMax", "image": "https://sandbox.vtpass.com/resources/products/200X200/showmax.jpg", "minimum_amount": "100", "maximum_amount": "500000"}
]
```
Use it **only for the Showmax logo**. Do not merge it into the smartcard provider list, and do not read it as "Showmax is on": `GET /bills/services` still decides that. The list is sent whether or not the flag is on, and is empty if VTPass stops listing Showmax. The image URL above is the fake client's; the real one is whatever VTPass sends and may be `null`, so keep a fallback tile.

## Showmax service fee (2026-11-01) [NOT YET CAPTURED LIVE]

Shapes below come from the API tests, not a live capture; replace them with captures after the staging deploy. This supersedes the Showmax amounts in the captures above, which predate the fee.

* `GET /bills/showmax/plans`: each plan adds `service_fee` and `total_amount`, for example `"price": "8400.00", "service_fee": "100.00", "total_amount": "8500.00"`. Both are `null` on cable plans.
* `POST /bills/showmax`: `expected_amount` is the **total**, not the plan price. Sending the plan price returns 409 `PRICE_CHANGED`, with `details.current_amount` as the total.
* The response adds `fee`; `amount` is the total. On the transaction, `amount` is the total debited, `fee` is part of it, and `meta.plan_price` is the plan price.
* **Show the fee before payment and on the result.** Do not compare `delivered_amount_ngn` with `amount` on these transactions: compare it with `meta.plan_price`.

## Education (WAEC, JAMB) [app capture (fake provider)]
`GET /bills/education/products?exam=waec` [16] (`exam=jamb` is [17]):
```json
{"success": true, "data": {"exam": "waec", "products": [{"service_id": "waec", "variation_code": "waecdirect", "name": "WAEC Result Checker PIN", "price": "900.00", "validity": null, "max_quantity": 5}, {"service_id": "waec-registration", "variation_code": "waec-registraion", "name": "WAEC GCE Registration PIN", "price": "14450.00", "validity": null, "max_quantity": 1}], "unavailable_services": []}, "error": null, "request_id": "47cb277fd0eb49b89ff387e162e5e455"}
```
* `price` is the **unit** price. `validity` is `null` for these products. `max_quantity` bounds the stepper (waec 5, waec-registration 1, jamb 1).
* `unavailable_services` is a list of service ids of that exam whose catalogue failed (for example `["waec-registration"]`): show those as unavailable, not as empty. **NOT captured with a non-empty list** (the fake provider cannot fail one catalogue; shape from code and tests). Captured only as `[]`.
* The variation code is spelled `waec-registraion` (VTPass's spelling). Take it from the products list; never hardcode it.
* `exam=neco` is a 422 `VALIDATION_ERROR` [18].

`POST /bills/education/validate-jamb` [28] (no PIN token, no idempotency key). Request `{"profile_id": "0123456789", "variation_code": "utme-mock"}`:
```json
{"success": true, "data": {"profile_id": "0123456789", "variation_code": "utme-mock", "customer_name": "FAKE CANDIDATE 6789"}, "error": null, "request_id": "317c014fdfe741869df451d0a639cb58"}
```
Show `customer_name` to the user for confirmation. The validation is remembered server side for 5 minutes. A profile id that is not exactly 10 digits is a 422 `VALIDATION_ERROR` [29]. The `INVALID_JAMB_PROFILE` (400) path was NOT captured (the fake accepts any 10 digit profile).

`POST /bills/education` [19]. Request `{"service_id": "waec", "variation_code": "waecdirect", "quantity": 2, "expected_amount": "1800.00"}` (`expected_amount` is the TOTAL, unit price x quantity). Response 200:
```json
{"success": true, "data": {"reference": "202610311632TMP292e1bPTFZV5Q4Q2", "status": "success", "amount": "1800.00", "quantity": 2}, "error": null, "request_id": "d9621f5156994f449b3bdc1e6c8c43c3"}
```
**No PINs in the response.** Note this response has `quantity`; the Showmax one has `plan_name` instead.

`GET /transactions/{reference}` for that purchase [20]:
```json
{"success": true, "data": {"reference": "202610311632TMP292e1bPTFZV5Q4Q2", "type": "education", "status": "success", "amount": "1800.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-10-31T15:32:12.600959Z", "meta": {"exam": "waec", "phone": "08000000001", "provider": "WAEC", "quantity": 2, "plan_code": "waecdirect", "plan_name": "WAEC Result Checker PIN", "service_id": "waec", "delivered_items": [{"kind": "pin", "value": "PLACEHOLDER-PIN-0001", "serial": "PLACEHOLDER-SERIAL-0001"}, {"kind": "pin", "value": "PLACEHOLDER-PIN-0001", "serial": "PLACEHOLDER-SERIAL-0001"}], "vtpass_transaction_id": "vtp_202610311632"}}, "error": null, "request_id": "c1200da7cba44edfb452963e4f43f5be"}
```
Registration [26]: `delivered_items` is `[{"kind": "token", "value": "PLACEHOLDER-TOKEN-0001", "serial": null}]`. JAMB [31]: `[{"kind": "pin", "value": "PLACEHOLDER-PIN-0001", "serial": null}]`, and `meta` also carries `profile_id` and `customer_name`.

**`delivered_items` entry**: `{"kind": "pin" | "token" | "voucher", "value": "...", "serial": "..." | null}`. `serial` is present on every entry (null when there is none). Result checker cards carry a serial; registration tokens, JAMB PINs and vouchers did not in these captures. Items are only on the owner's transaction detail; list views never carry them.

**JAMB purchase without a fresh validation** [27] is 409 and nothing is debited:
```json
{"success": false, "data": null, "error": {"code": "JAMB_VALIDATION_REQUIRED", "message": "Verify the JAMB profile again before buying.", "details": null}, "request_id": "b6573ea48ab84ca2ae8cce3761987daa"}
```
Call `validate-jamb`, then resubmit. After validating, the same purchase succeeded [30] (`{"reference": "...", "status": "success", "amount": "7700.00", "quantity": 1}`).

## International airtime catalog [app capture (fake provider)]
`GET /bills/airtime/international/countries` [34] (Nigeria is filtered out; entries trimmed to the first):
```json
{"success": true, "data": {"countries": [{"code": "GH", "name": "Ghana", "currency": "GHS", "dial_prefix": "+233", "flag_url": "https://sandbox.vtpass.com/resources/flags/gh.png"}, "...3 more: KE, GB, US"]}, "error": null, "request_id": "6755ff830da149ffbbc3d0f5c4312e63"}
```
`GET /bills/airtime/international/operators?code=GH` [35]:
```json
{"success": true, "data": {"country_code": "GH", "operators": [{"operator_id": "5", "name": "Ghana MTN", "image_url": "https://sandbox.vtpass.com/resources/operators/5.png"}, "...2 more: 537 Ghana AirtelTigo, 278 Ghana Telecel (Vodafone)"]}, "error": null, "request_id": "5b6075adee2e4375a4dea7ce9618c538"}
```
A country VTPass lists but offers no top-up for (here `GB`) is a **200 with `"operators": []`** [36], not an error. `code` must be two uppercase letters; `gh` is a 422 `VALIDATION_ERROR` [37]. The country and operator lists come from the fake provider; the real VTPass lists were not captured through the app.

## International airtime purchase [app capture: pay and requery real sandbox, catalog fake]
Captures: `docs/captures/intl-airtime-purchase/NN-*.json`, cited as [i01] to [i16]. Provider bodies: `docs/captures/vtpass-intl-airtime/`. **The variation rows below come from the fake provider, shaped from live rows recorded 2026-10-31**, because the sandbox cannot price anything: it returns the same 1,938 rows for every operator, all `fixedPrice: "Yes"`, `variation_amount: "0.00"`, no rate, no charge, no currency. Those rows are dropped, so **on staging against the sandbox this endpoint returns an empty list**.

`GET /bills/airtime/international/variations?operator_id=5` [i01]:
```json
{"operator_id": "5", "currency": "GHS", "variations": [
  {"variation_code": "5", "name": "Enter flexible amount", "fixed_price": false, "foreign_amount": null, "min_amount": "1.00", "max_amount": "500.00", "rate": "132.23", "charged_amount": null},
  {"variation_code": "18263", "name": "2.50GHS IDD Bundle (30.4Mins)", "fixed_price": true, "foreign_amount": "2.50", "min_amount": null, "max_amount": null, "rate": null, "charged_amount": "330.56"}
]}
```
No variations is a 200 with `"variations": []` and `"currency": ""` [i02]. Show an empty state, not an error. Cached 30 minutes for browsing, but the purchase always re-prices live.

`POST /bills/airtime/international`, with `Idempotency-Key` and `X-Pin-Token` [i03]:
```json
{"country_code": "GH", "operator_id": "5", "variation_code": "5", "phone": "08011111111", "amount": "5", "expected_amount": "661.15"}
```
```json
{"reference": "202611012321TMPdf5205XXRDC24GT1", "status": "success", "amount": "661.15", "foreign_amount": "5.00", "currency": "GHS"}
```
* `amount` is **foreign currency**, at most 2 decimals. `expected_amount` and the response `amount` are **naira**. Same word, different currency: do not mix them up. The transaction detail keeps `amount` in naira too, with `meta.foreign_amount`, `meta.foreign_currency`, `meta.rate`, `meta.provider` (operator), `meta.phone` [i04].
* Flexible charge: `rate` x `amount`, rounded half-up to kobo. Fixed charge: `charged_amount`; a client `amount` on a fixed row is ignored. There is no fee.
* `phone`: dial prefix plus local number, digits only. `+`, spaces and dashes are stripped server-side. 6 to 15 digits.
* A failed purchase is a 200 with `"status": "failed"` and a full refund [i08]. VTPass code 010 on the sandbox.
* Same key replays the stored body, same `request_id` [i06]. Same key with a different body is 409 [i07].

Errors, verbatim: 409 `PRICE_CHANGED` "The price has changed. Please review the new price.", `details.current_amount` "661.15" [i11]. 400 `INVALID_AMOUNT` "Enter an amount within the allowed range.", `details` `{"min_amount": "1.00", "max_amount": "500.00"}`, also when `amount` is missing on a flexible row [i12], [i13]. 400 `UNKNOWN_INTL_OPERATOR` "Unknown operator for GB" [i14]. 400 `UNKNOWN_INTL_VARIATION` "Unknown variation 'nope'" [i15]. 422 `VALIDATION_ERROR` [i16]. Not captured, covered by tests: 503 `VTPASS_UNAVAILABLE` "International airtime is temporarily unavailable. Please try again shortly." (including when the live list is empty at purchase), 503 `SERVICE_UNAVAILABLE` with the flag off, 402, 423, 409 `TX_IN_FLIGHT`.

**UX:** the rate is live, so PRICE_CHANGED is normal here. Refetch variations and show the new "You pay" before allowing another attempt; never retry silently. Do not expose a Pay Again action: this type has none.

## Errors the FE must handle
Rows marked **[captured]** were returned by the running app (fake provider); the rest are **NOT captured** and come from code and tests.
| Status | `error.code` | Meaning and what to do |
|---|---|---|
| 409 | `PRICE_CHANGED` **[captured, 13, 23]** | `error.details.current_amount` (string) is the new price, for example Showmax `"8400.00"`, education `"1800.00"` (the new TOTAL). Messages: "The plan price has changed. Please review the new price." (Showmax) and "The price has changed. Please review the new price." (education). **Show the new price and ask the user to confirm again**; never silently resubmit. No debit happened. |
| 503 | `SERVICE_UNAVAILABLE` **[captured, 02 to 06]** | Service switched off. Hide it. |
| 409 | `TX_IN_FLIGHT` **[captured, 32, 33]** | See below. Message "Transaction is still being processed; retry shortly". |
| 409 | `JAMB_VALIDATION_REQUIRED` **[captured, 27]** | Call `validate-jamb` again, then resubmit. |
| 409 | `IDEMPOTENCY_CONFLICT` **[captured, 12]** | Same key reused with a different body ("Idempotency key reused with different request"). Bug on the client. |
| 422 | `VALIDATION_ERROR` **[captured, 15, 18, 22, 24, 29, 37]** | Request schema rejected the input. `error.details` is a list of `{type, loc, msg, input, ctx}`. Quantity above 5 [22] ("Input should be less than or equal to 5"), `waec-registration` with quantity 2 [24] ("Value error, This service is one PIN per purchase"), bad phone [15], bad exam [18], bad JAMB profile [29], bad country code [37] all land here. |
| 503 | `VTPASS_UNAVAILABLE` NOT captured | Plan or catalogue lookup failed. Nothing was charged, the key was released: try again shortly (same key is fine). |
| 400 | `UNKNOWN_EDUCATION_SERVICE`, `UNKNOWN_EDUCATION_PRODUCT`, `INVALID_JAMB_PROFILE`, `UNKNOWN_CABLE_PLAN` NOT captured | Bad input or stale catalogue; refresh products. |
| 422 | `INVALID_EDUCATION_REQUEST` NOT captured | Raised by the service layer only. **Every quantity violation we could send was stopped earlier by the request schema as `VALIDATION_ERROR`**, so do not rely on this code for the quantity stepper; bound it with `max_quantity`. |
| 402 | `INSUFFICIENT_BALANCE` NOT captured | Wallet too low. |
| 423 | `WALLET_SPEND_LOCKED` NOT captured | Wallet on hold until KYC upgrade. |

**`TX_IN_FLIGHT`**: a previous attempt with this `Idempotency-Key` is still processing, or crashed after the wallet was debited.
With the transaction known [32]:
```json
{"success": false, "data": null, "error": {"code": "TX_IN_FLIGHT", "message": "Transaction is still being processed; retry shortly", "details": {"reference": "202610311632TMP292e1b18YQTPW8GF"}}, "request_id": "e2e08eca09a24cb0ac4ab9d0f05a4cc4"}
```
Without it [33], **`details` is `null`, not absent**:
```json
{"success": false, "data": null, "error": {"code": "TX_IN_FLIGHT", "message": "Transaction is still being processed; retry shortly", "details": null}, "request_id": "e9b1b6d21b014559865377e002a6088d"}
```
When `details.reference` is present, poll `GET /transactions/{reference}` instead of retrying. The key stays held for **24 hours** after a crash, so never mint a new key for the same purchase and never tell the user their wallet was not charged. When `details` is null, retry with the SAME key shortly.
*Caveat on how these two were produced:* the HTTP responses are real, but the in-flight state was created by writing the Redis sentinel through `IdempotencyService` (what a request that crashed after the debit leaves behind), because the fake provider never crashes. A real crash was not reproduced.

## State machine and polling (NOT captured; from code and tests)
Every purchase in the captures finished `success` in the same request, because the fake provider answers instantly. The pending path was not exercised through the app.
States on the transaction: `pending` -> `processing` -> `success` or `failed` (a failed purchase is refunded as a separate `refund` row).
* The purchase response can be `processing` (provider pending, or a transient error). Poll `GET /transactions/{reference}` about every 3 seconds for the first 30 seconds, then every 15 seconds, and stop and tell the user "we will notify you" after about 2 minutes. The reconcile worker and VTPass webhook finish it.
* **`processing` can now last much longer.** When VTPass gives an unclear answer (`083`, `015`, an empty body) the backend holds the purchase instead of refunding it. If VTPass never received it, the refund lands after about 30 minutes, with the usual failure notification. Otherwise it stays `processing` until VTPass answers, which can be hours, and ops is alerted after 6. Never tell the user a `processing` purchase failed or was refunded. Timings from code and tests, NOT captured through the app.
* **An idempotent replay returns the first cached response.** Captured: the replay is identical to the first response, including `request_id` [11], [21]. By design that cached `status` can still say `processing` after the transaction has succeeded (NOT captured, since every capture was already `success`). **Always poll by `reference`; never trust the replayed `status`.**
* Delivered items arrive when the tx becomes `success`. A `success` tx can carry `meta.delivery_issue` (`items_missing`, `items_short`): show "Your purchase went through; support is retrieving your code" and do not retry the purchase. NOT captured.

## UX consequences to surface
* **Price changes:** show the new price (see `PRICE_CHANGED`) and require a fresh confirmation.
* **Codes live in the app:** the response carries no PIN or voucher [09], [19]. Send the user to the transaction detail to read it.
* **Email delivery:** PINs and vouchers are emailed **only to a verified email address**; a push is always sent. Unverified users must read them in the app. Tell unverified users to look in the app, not their inbox. NOT captured (email and push go to fakes here; from tests).
* **A crashed attempt locks the key for 24 hours.** Use the returned `reference`, do not offer "try again" with a new key.
* **Quantity:** WAEC up to `max_quantity` (5); WAEC registration and JAMB are one per purchase. The sandbox once returned 3 cards for quantity 2 (surplus is kept and shown); the fake returned exactly 2, so the count is not a fake-provider guarantee.
* **Fees (Showmax):** Adebayo's launch decision is that the user pays the plan price and any VTPass fee is absorbed by us; no fee is charged to the user. Captured: `amount` `8400.00`, `fee` `0.00` [09], [10]. Do not add a fee line to the Showmax screen.
* **Admin console** (`GET /admin/transactions/{reference}`, cookie session from `POST /admin/login`) [38], [39]: `meta.delivered_items[].value` is masked to `****` plus the last four characters (for example `****W8GF`). **`serial` is NOT masked there yet** (`mask_tx_meta` leaves `serial` as is, and the committed capture shows a placeholder because the capture script redacts every serial). See SOP follow-ups. The user object is nested under `data.user`; the transaction `type` is `cable` for Showmax.

## Real VTPass bodies (verbatim captures, sandbox, 2026-10-31)
Placeholders: `PLACEHOLDER-*` values replaced real PINs/tokens/vouchers; `merchant@example.invalid` and `08000000000` replace merchant contact data. These are what the backend parses, shown so you understand why some states look odd.

### JAMB variations (`jamb_variations.json`)
```json
{
  "response_description": "000",
  "content": {
    "ServiceName": "JAMB PIN VENDING (UTME & Direct Entry)",
    "serviceID": "jamb",
    "convinience_fee": "0 %",
    "variations": [
      {
        "variation_code": "utme-mock",
        "name": "UTME PIN (with mock)",
        "variation_amount": "7700.00",
        "fixedPrice": "Yes"
      },
      {
        "variation_code": "utme-no-mock",
        "name": "UTME PIN (without mock)",
        "variation_amount": "6200.00",
        "fixedPrice": "Yes"
      }
    ],
    "varations": [
      {
        "variation_code": "utme-mock",
        "name": "UTME PIN (with mock)",
        "variation_amount": "7700.00",
        "fixedPrice": "Yes"
      },
      {
        "variation_code": "utme-no-mock",
        "name": "UTME PIN (without mock)",
        "variation_amount": "6200.00",
        "fixedPrice": "Yes"
      }
    ]
  }
}
```
### JAMB merchant-verify, profile `0123456789` (`jamb_merchant_verify.json`)
```json
{
  "code": "000",
  "content": {
    "Customer_Name": "Capital James",
    "Customer_Account_Type": "UTMEWM",
    "commission_details": {
      "amount": null,
      "rate": "100.00",
      "rate_type": "flat",
      "computation_type": "default"
    }
  }
}
```
### JAMB pay (`jamb_pay.json`) code `000`, status `delivered`
```json
{
  "code": "000",
  "content": {
    "transactions": {
      "status": "delivered",
      "product_name": "JAMB PIN VENDING (UTME & Direct Entry)",
      "unique_element": "0123456789",
      "unit_price": "7700",
      "quantity": 1,
      "service_verification": null,
      "channel": "api",
      "commission": "100.00",
      "total_amount": 7600,
      "discount": null,
      "type": "Education",
      "email": "merchant@example.invalid",
      "phone": "08000000000",
      "name": null,
      "convinience_fee": 0,
      "amount": "7700",
      "platform": "api",
      "method": "api",
      "transactionId": "17934504431908904372169194",
      "commission_details": {
        "amount": "100.00",
        "rate": "100.00",
        "rate_type": "flat",
        "computation_type": "default"
      }
    }
  },
  "response_description": "TRANSACTION SUCCESSFUL",
  "requestId": "202610311340TMP0000003VAKK4CSN1",
  "amount": 7700,
  "transaction_date": "2026-10-31T12:40:43.000000Z",
  "purchased_code": "PLACEHOLDER-PURCHASED_CODE",
  "Pin": "PLACEHOLDER-PIN"
}
```
### WAEC registration pay (`waec_registration_pay.json`) code `000`, status `delivered`
Note VTPass spells the variation code `waec-registraion`; the app takes it from the products list, never hardcode it.
```json
{
  "code": "000",
  "content": {
    "transactions": {
      "status": "delivered",
      "product_name": "WAEC Registration PIN",
      "unique_element": "08011111111",
      "unit_price": "14450.00",
      "quantity": 1,
      "service_verification": null,
      "channel": "api",
      "commission": "150.00",
      "total_amount": 14300,
      "discount": null,
      "type": "Education",
      "email": "merchant@example.invalid",
      "phone": "08000000000",
      "name": null,
      "convinience_fee": 0,
      "amount": 14450,
      "platform": "api",
      "method": "api",
      "transactionId": "17934503770627738346989979",
      "commission_details": {
        "amount": "150.00",
        "rate": "150.00",
        "rate_type": "flat",
        "computation_type": "default"
      }
    }
  },
  "response_description": "TRANSACTION SUCCESSFUL",
  "requestId": "202610311339TMP0000008G2AMTZF0H",
  "amount": 14450,
  "transaction_date": "2026-10-31T12:39:37.000000Z",
  "purchased_code": "PLACEHOLDER-PURCHASED_CODE",
  "tokens": [
    "PLACEHOLDER-TOKENS"
  ]
}
```
### WAEC quantity 2 pay (`waec_quantity_2_pay.json`)
`amount` is the full total (1800); three cards came back for quantity 2.
```json
{
  "code": "000",
  "content": {
    "transactions": {
      "status": "delivered",
      "product_name": "WAEC Result Checker PIN",
      "unique_element": "08011111111",
      "unit_price": "900.00",
      "quantity": 2,
      "service_verification": null,
      "channel": "api",
      "commission": "100.00",
      "total_amount": 1700,
      "discount": null,
      "type": "Education",
      "email": "merchant@example.invalid",
      "phone": "08000000000",
      "name": null,
      "convinience_fee": 0,
      "amount": 1800,
      "platform": "api",
      "method": "api",
      "transactionId": "17934442027739657623362970",
      "commission_details": {
        "amount": "100.00",
        "rate": "100.00",
        "rate_type": "flat",
        "computation_type": "default"
      }
    }
  },
  "response_description": "TRANSACTION SUCCESSFUL",
  "requestId": "202610311156TMP0000005C7ZF3DS0W",
  "amount": 1800,
  "transaction_date": "2026-10-31T10:56:42.000000Z",
  "purchased_code": "PLACEHOLDER-PURCHASED_CODE",
  "cards": [
    {
      "Serial": "PLACEHOLDER-SERIAL",
      "Pin": "PLACEHOLDER-PIN"
    },
    {
      "Serial": "PLACEHOLDER-SERIAL",
      "Pin": "PLACEHOLDER-PIN"
    },
    {
      "Serial": "PLACEHOLDER-SERIAL",
      "Pin": "PLACEHOLDER-PIN"
    }
  ]
}
```
### Showmax pay with simulated-pending number `201000000000` (`showmax_pending_pay.json`)
**Code `000` but `content.transactions.status` is `pending`.** The backend treats this as pending, not delivered. Its requery (`showmax_pending_requery.json`) also answers `000` with status `pending`. WAEC with phone `201000000000` behaves the same (`waec_pending_*`), and even carries `cards`, so a pending WAEC tx can arrive with items already present.
```json
{
  "code": "000",
  "content": {
    "transactions": {
      "status": "pending",
      "product_name": "ShowMax",
      "unique_element": "201000000000",
      "unit_price": "8400.00",
      "quantity": 1,
      "service_verification": null,
      "channel": "api",
      "commission": 84,
      "total_amount": 8416,
      "discount": null,
      "type": "TV Subscription",
      "email": "merchant@example.invalid",
      "phone": "08000000000",
      "name": null,
      "convinience_fee": 100,
      "amount": "8400.00",
      "platform": "api",
      "method": "api",
      "transactionId": "17934503977602346318404131",
      "commission_details": {
        "amount": 84,
        "rate": "1.00",
        "rate_type": "percent",
        "computation_type": "default"
      }
    }
  },
  "response_description": "TRANSACTION PROCESSING - PENDING",
  "requestId": "202610311339TMP000000Y1YH3V5Y44",
  "amount": 8400,
  "transaction_date": "2026-10-31T12:39:57.000000Z",
  "purchased_code": "PLACEHOLDER-PURCHASED_CODE"
}
```


## Verification table
Legend: **A** = captured from the running app with the FAKE provider (local uvicorn, scratch DB; not sandbox, not live); **S** = verbatim sandbox capture of a VTPass body (not through our app); **N** = NOT captured, source named.
| Behaviour | Status |
|---|---|
| `GET /bills/services` all off and all on | A [01], [07] |
| `streaming` (Showmax logo) on `GET /bills/cable/providers` | A (`docs/captures/service-logos/03`); the real VTPass image URL is N |
| 503 `SERVICE_UNAVAILABLE` on GET and POST routes when off | A [02] to [06] |
| Showmax plans, purchase, replay, `IDEMPOTENCY_CONFLICT`, `PRICE_CHANGED`, `+234` phone, bad phone 422 | A [08] to [15] |
| Showmax `GET /transactions/{ref}` with `delivered_items` (voucher), `type: "cable"`, `fee: "0.00"` | A [10]; the voucher value is the fake's, format of a real Showmax voucher is N |
| Education products for waec and jamb, `max_quantity` | A [16], [17] |
| `unavailable_services` with a non-empty list | N (code and tests; captured only as `[]`) |
| `validate-jamb`, JAMB purchase without validation (409), JAMB purchase after validation | A [27], [28], [30] |
| WAEC quantity 2 purchase, replay, detail with `delivered_items` | A [19] to [21]; item count is the fake's (2), the sandbox gave 3 |
| WAEC registration and JAMB detail (`token`, `pin`) | A [26], [31] |
| Quantity above max, registration quantity 2, bad exam, bad JAMB profile, bad country (all `VALIDATION_ERROR`, `details` is a list) | A [18], [22], [24], [29], [37] |
| `TX_IN_FLIGHT` with and without `details.reference` | A [32], [33] with the Redis sentinel pre-seeded; a real crash after debit was not reproduced |
| Replay returns identical body incl. `request_id` | A [11], [21] |
| Replay `status` stale at `processing` after the tx succeeded | N (code and tests; all captured purchases were already `success`) |
| International countries, operators, empty operators for GB, bad code | A [34] to [37]; lists are the fake's |
| Admin transaction detail, `value` masked, `serial` not masked | A [38], [39]; serial behaviour also from `app/utils/masking.py` |
| `VTPASS_UNAVAILABLE`, `UNKNOWN_*`, `INVALID_JAMB_PROFILE`, `INVALID_EDUCATION_REQUEST`, `INSUFFICIENT_BALANCE`, `WALLET_SPEND_LOCKED` | N (code and tests) |
| Pending/processing path, polling cadence, `delivery_issue` | N (code and tests; fake answers instantly) |
| Verified-email-only delivery of PINs; push always sent | N (tests) |
| VTPass JAMB verify and pay bodies | S |
| VTPass WAEC registration pay body | S |
| VTPass WAEC quantity 2 amount and cards | S |
| VTPass `000` with status `pending` (Showmax, WAEC) and its requery | S |
| VTPass Showmax delivered voucher body (`showmax_pay.json`) | S |
| `purchased_code` formats (`Pin : ..`, `Token: ..`, `Serial No:.., Pin: ..`) | S, masked shapes recorded, values not committed |
| Webhook voucher shape for Showmax | N (needs a live round trip) |
| Production availability: "Service is Not Valid" for `showmax`, `jamb`, `waec-registration` | N here; reported to this task by the lead |
| Intl variations list, empty list | App, catalog from fake provider [i01], [i02]. Sandbox rows have no price |
| Intl flexible purchase delivered, no false refund, exact debit | Y: real sandbox pay [i03] to [i06] |
| Intl failure and full refund | Y: real sandbox code 010 [i08] |
| Intl idempotent replay, conflict, PRICE_CHANGED, 400s, 422 | Y: app [i06], [i07], [i11] to [i16] |
| Intl pending | Partly: provider pay and requery captured raw (`pay-pending-number`); through the app by test with that body. Sandbox keys test numbers on `phone`, which the app fills with the buyer's number [i09] |
| Intl fixed purchase delivered | N: no priced row exists on the sandbox; tests only |
| What live VTPass charges and delivers for a given `amount` | N: needs the one approved real purchase |
