# FE Integration Guide: new VTPass services (Showmax, WAEC, JAMB, international airtime catalog)

Status: **backend built, flags off by default, not yet captured from the running app.** Read the trust levels first.

> Trust levels. Every VTPass body below is **pasted verbatim from real sandbox captures** in `docs/captures/vtpass-education/` (PINs, tokens and merchant contact replaced by placeholders, structure untouched). Every **app-level** shape (our routes, envelopes, error bodies) is marked "not yet captured from the running app; from tests". Capturing them live is a follow-up at plan Task 18. Do not treat those as verified.

## What the features are
* **Showmax**: buy a Showmax voucher for a plan. The voucher is shown to the user after delivery.
* **WAEC**: result checker PINs (`waec`, up to 5 per purchase) and registration tokens (`waec-registration`, 1 per purchase).
* **JAMB**: one UTME PIN per purchase, after verifying the candidate's 10 digit profile code.
* **International airtime**: country and operator lists only. No purchase route yet.
All are hidden until the server enables them.

## Auth and common rules (not yet captured from the running app; from tests)
* Bearer access token. Purchases also need `X-Pin-Token` and a unique `Idempotency-Key` (reuse the SAME key when retrying the same purchase).
* Success envelope (from `app/utils/responses.py`): `{"success": true, "data": ..., "error": null, "request_id": ...}`. Errors read as `r.json()["error"]["code"]` in tests, with optional `error.details`.

## Availability: `GET /bills/services` (not yet captured from the running app; from tests)
`data` is `{"enabled": ["waec"]}` (list of enabled service ids; `{"enabled": []}` when all are off). Hide a tile unless its id is present. Ids: `showmax`, `waec`, `jamb`, `international_airtime` (`waec` also covers `waec-registration`).
A disabled service answers its routes with **503 `SERVICE_UNAVAILABLE`**, message "This service is not available right now". Treat as "hide the tile", not as a retry.

## Endpoints (all not yet captured from the running app; from tests)
| Route | Notes |
|---|---|
| `GET /bills/showmax/plans` | plans with `variation_code`, `name`, `price` |
| `POST /bills/showmax` | body `phone`, `variation_code`, `expected_amount`. `phone` accepts `08..`, `234..`, `+234..`; the server normalises to `08..`; anything else is 422. Response `data`: `reference`, `status`, `plan_name`, `amount`. **No voucher in the response.** |
| `GET /bills/education/products?exam=waec|jamb` | `data`: `exam`, `products[]` (`service_id`, `variation_code`, `name`, `price` = unit price, `validity`, **`max_quantity`**), **`unavailable_services`** (service ids of that exam whose catalogue failed, for example `["waec-registration"]`; show those as unavailable, not as empty). |
| `POST /bills/education/validate-jamb` | body `profile_id` (exactly 10 digits), `variation_code`. `data`: `profile_id`, `variation_code`, `customer_name`. Show the name to the user for confirmation. |
| `POST /bills/education` | body `service_id`, `variation_code`, `quantity`, `profile_id` (jamb only), `expected_amount` = TOTAL (unit price x quantity). Response `data`: `reference`, `status`, ... **No PINs in the response.** |
| `GET /bills/airtime/international/countries`, `.../operators?code=XX` (two letter country) | catalog only; hidden while `international_airtime` is off |
| `GET /transactions/{reference}` | the **only** place the owner reads PINs, tokens and vouchers (`meta.delivered_items`). List views never carry them. |

`delivered_items` entry shape (from code, `app/services/delivered_items.py`; not captured): `{"kind": "pin"|"token"|"voucher", "value": "...", "serial": "..." | null}`.

## Errors the FE must handle (not yet captured from the running app; from tests)
| Status | `error.code` | Meaning and what to do |
|---|---|---|
| 409 | `PRICE_CHANGED` | `error.details.current_amount` (string, for example `"8400.00"`) is the new price. **Show the new price and ask the user to confirm again**; never silently resubmit. No debit happened. |
| 503 | `SERVICE_UNAVAILABLE` | Service switched off. Hide it. |
| 503 | `VTPASS_UNAVAILABLE` | Plan or catalogue lookup failed. Nothing was charged, the key was released: try again shortly (same key is fine). |
| 409 | `TX_IN_FLIGHT` | A previous attempt with this `Idempotency-Key` is still processing, or crashed after the wallet was debited. **`error.details.reference` is present when the transaction already exists**: poll `GET /transactions/{reference}` instead of retrying. The key stays held for **24 hours** after a crash, so never mint a new key for the same purchase and never tell the user their wallet was not charged. When `details` is absent, retry with the SAME key shortly. |
| 409 | `JAMB_VALIDATION_REQUIRED` | Call `validate-jamb` again (the cached verification expired), then resubmit. |
| 409 | `IDEMPOTENCY_CONFLICT` | Same key reused with a different body. Bug on the client. |
| 400 | `UNKNOWN_EDUCATION_SERVICE`, `UNKNOWN_EDUCATION_PRODUCT`, `INVALID_JAMB_PROFILE` | Bad input or stale catalogue; refresh products. |
| 422 | `INVALID_EDUCATION_REQUEST` | For example quantity above `max_quantity`; the request schema also rejects `jamb` / `waec-registration` with quantity other than 1. Use `max_quantity` from the products response to bound the stepper. |
| 402 | `INSUFFICIENT_BALANCE` | Wallet too low. |
| 423 | `WALLET_SPEND_LOCKED` | Wallet on hold until KYC upgrade. |

## State machine and polling
States on the transaction: `pending` -> `processing` -> `success` or `failed` (a failed purchase is refunded as a separate `refund` row).
* The purchase response can be `processing` (provider pending, or a transient error). Poll `GET /transactions/{reference}` about every 3 seconds for the first 30 seconds, then every 15 seconds, and stop and tell the user "we will notify you" after about 2 minutes. The reconcile worker and VTPass webhook finish it.
* **An idempotent replay returns the first cached response, whose `status` may still say `processing` even though the transaction has since succeeded. Always poll by `reference`; never trust the replayed `status`.**
* Delivered items arrive when the tx becomes `success`. A `success` tx can carry `meta.delivery_issue` (`items_missing`, `items_short`): show "Your purchase went through; support is retrieving your code" and do not retry the purchase.

## UX consequences to surface
* **Price changes:** show the new price (see `PRICE_CHANGED`) and require a fresh confirmation.
* **Codes live in the app:** the response carries no PIN. Send the user to the transaction detail to read it.
* **Email delivery:** PINs and vouchers are emailed **only to a verified email address**. Unverified users must read them in the app; a push is always sent. Tell unverified users to look in the app, not their inbox.
* **A crashed attempt locks the key for 24 hours.** Use the returned `reference`, do not offer "try again" with a new key.
* **Quantity:** WAEC up to `max_quantity` (5); WAEC registration and JAMB are one per purchase. The sandbox once returned 3 cards for quantity 2 (surplus is kept and shown).
* **Fees (Showmax):** the plan price shown is what the user pays; internal fee handling is not FE concern but the flag stays off until pricing is decided.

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
| Behaviour | Status |
|---|---|
| VTPass JAMB verify and pay bodies | verified-live (sandbox capture) |
| VTPass WAEC registration pay body | verified-live (sandbox capture) |
| VTPass WAEC quantity 2 amount and cards | verified-live (sandbox capture) |
| VTPass `000` with status `pending` (Showmax, WAEC) and its requery | verified-live (sandbox capture) |
| VTPass Showmax delivered voucher body (`showmax_pay.json`) | verified-live (sandbox capture) |
| `purchased_code` formats (`Pin : ..`, `Token: ..`, `Serial No:.., Pin: ..`) | observed in sandbox; masked shapes recorded, values not committed |
| `GET /bills/services` body | from tests, not yet captured from the running app |
| Showmax and education request and response bodies | from tests, not yet captured from the running app |
| Error codes `PRICE_CHANGED`, `SERVICE_UNAVAILABLE`, `TX_IN_FLIGHT` (+ `details.reference`), `JAMB_VALIDATION_REQUIRED` | from tests, not yet captured from the running app |
| `max_quantity`, `unavailable_services` fields | from tests / code, not yet captured from the running app |
| Verified-email-only delivery of PINs | from tests, not yet captured from the running app |
| Replay `status` may stay `processing` | from tests, not yet captured from the running app |
| `GET /transactions/{reference}` `delivered_items` shape | from code, not yet captured from the running app |
| Webhook voucher shape for Showmax | NOT verified (needs a live round trip) |
| International airtime catalog bodies | not captured here; from tests |
