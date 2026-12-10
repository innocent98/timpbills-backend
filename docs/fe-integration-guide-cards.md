# FE integration guide: virtual cards (naira, Anchor)

> **Status (2026-12-10): create only (Task C3).** Funding, card payments, freeze, the
> card number reveal and "Report a problem" are added by Tasks C4 to C8, and this guide
> grows with each one. Everything is behind the `cards_enabled` flag (off by default).
>
> **Where the bodies come from.** Every body, status code and error string below is copied
> from a capture against the running app (local uvicorn, scratch Postgres, the FAKE Anchor
> card client), made by `scripts/capture_cards.py` into
> [`docs/captures/cards/`](captures/cards/). Capture file numbers are given as `[NN]`.
> Nothing here is from an Anchor sandbox or live: we have no naira card product yet
> (decision C1). Ids, tokens and identity data in the captures are placeholders.

## What the feature is

A user at **tier 2 or above** with an **Anchor wallet** can get **one** virtual naira card
for a one-off fee (₦1,000 by default). The card has its own balance: the user moves money
from their Timpbills balance onto the card, then pays online with it. The card number is
never sent by our API; the app shows it through Anchor's secure view (C7).

Creating a card takes the fee first, then asks Anchor for the card. Anchor usually answers
at once (`active`), sometimes later (`creating`, then `active`). If Anchor refuses, or the
card is not active within 30 minutes, the card is `failed` and the fee comes back.

## Endpoints

All need `Authorization: Bearer <access token>`. All return the usual envelope
(`success`, `data`, `error`, `request_id`).

| Method | Path | Purpose | Extra headers |
|---|---|---|---|
| GET | `/api/v1/cards` | Eligibility, limits, and the user's card (or `null`) | none |
| POST | `/api/v1/cards` | Create the card and take the fee | `X-Pin-Token`, `Idempotency-Key` |
| GET | `/api/v1/cards/{id}` | One card (the user's own only) | none |

### GET /api/v1/cards

Before any card [02]:

```json
{
  "success": true,
  "data": {
    "eligible": true,
    "reasons": [],
    "fee": "1000.00",
    "monthly_limit": "200000.00",
    "min_funding": "100.00",
    "card": null
  },
  "error": null,
  "request_id": "add78cefa18e41e4a46054b8397dbe74"
}
```

Not eligible (tier 1 user) [12]:

```json
"data": {
  "eligible": false,
  "reasons": ["tier"],
  "fee": "1000.00",
  "monthly_limit": "200000.00",
  "min_funding": "100.00",
  "card": null
}
```

`reasons` values and what to show:

| Reason | Meaning | App action |
|---|---|---|
| `tier` | Below the card tier (tier 2 by default) | Show "Upgrade your account" into the KYC flow |
| `wallet_not_anchor` | The user's money is not on Anchor yet | Show the account upgrade / migration entry point |
| `account_restricted` | Account on hold or wallet locked | Show "Contact support"; do not show create |
| `unavailable` | Cards are not offered to this user yet (no card product in this environment, or the Anchor rollout does not include them) | Hide the create button; show "Coming soon" |

Only `tier` was captured live [12]. The other three come from the service code and its
unit tests (`tests/services/test_card_service.py`), not a live capture.

With a card [08]: same shape, `card` filled (see "The card object").

### POST /api/v1/cards

Headers: `X-Pin-Token` (from `/auth/pin/verify`, reusable in its 5 minute window) and a
fresh `Idempotency-Key` (a UUID per tap of "Create card"; reuse it only to retry the same
tap). No body.

**Always 202 once the fee step has started**, whatever happened at Anchor. Read
`data.status`:

Anchor answered at once [05]:

```json
{
  "success": true,
  "data": {
    "id": "00000000-0000-0000-0000-c00000000001",
    "status": "active",
    "frozen_by_user": false,
    "last4": "8301",
    "masked_pan": "506099******8301",
    "currency": "NGN",
    "balance": "0.00",
    "spent_this_month": "0.00",
    "monthly_limit": "200000.00",
    "monthly_funding_left": "200000.00",
    "created_at": "2026-12-10T09:37:23.547256+00:00",
    "activated_at": "2026-12-10T09:37:23.600024+00:00",
    "message": null
  },
  "error": null,
  "request_id": "1702a4c458cf4603a33f475a3ff68372"
}
```

Anchor still preparing it [19]: `"status": "creating"`, `"activated_at": null`. `last4` and
`masked_pan` may already be filled (they were in the capture) or may be `null` (when the
answer from Anchor has not come back yet). Do not rely on either.

Anchor refused [16]:

```json
"data": {
  "id": "00000000-0000-0000-0000-c00000000002",
  "status": "failed",
  "last4": null,
  "masked_pan": null,
  "activated_at": null,
  "message": "We could not create your card. Your fee is on its way back to your balance.",
  ...
}
```

Same key again [06]: the same 202 body (stored answer); **no second fee**.

### GET /api/v1/cards/{id}

The card object alone [09]. Someone else's card id, or an unknown id, is 404 [14] [10]:

```json
{
  "success": false,
  "data": null,
  "error": {"code": "CARD_NOT_FOUND", "message": "We could not find that card.", "details": null},
  "request_id": "771278e783924165871d248bbae53c20"
}
```

## The card object

| Field | Type | Notes |
|---|---|---|
| `id` | UUID string | Our card id (not Anchor's) |
| `status` | string | `creating`, `active`, `frozen`, `failed`, `unavailable`, `closing`, `closed` |
| `frozen_by_user` | bool | The user's own freeze (C6). Always `false` in C3 |
| `last4` | string or `null` | `null` until Anchor has made the card |
| `masked_pan` | string or `null` | BIN and last 4 only, e.g. `506099******8301` |
| `currency` | string | `NGN` |
| `balance` | money string | The card's own balance (C4 fills it) |
| `spent_this_month` | money string | Card payments this month, Lagos time (C5) |
| `monthly_limit` | money string | Most that can be moved onto the card in a month |
| `monthly_funding_left` | money string | What is left of that this month |
| `created_at`, `activated_at` | ISO 8601 or `null` | `activated_at` is `null` until `active` |
| `message` | string or `null` | Text to show as is, for `failed` and `unavailable` only |

**Money is a string with two decimals.** Never parse it as a float for display.

## Errors the app must handle

| Status | `code` | Exact `message` | When | Capture |
|---|---|---|---|---|
| 403 | `FEATURE_DISABLED` | `Virtual cards are not available yet.` | Flag off; every `/cards` route | [01] |
| 403 | `CARD_NOT_ELIGIBLE` | `You cannot get a virtual card yet.` | Create when not eligible; `details.reasons` as above | [13] |
| 409 | `CARD_EXISTS` | `You already have a virtual card.` | Create with a new key while a card is `creating`, `active`, `frozen`, `unavailable` or `closing` | [07] |
| 402 | `INSUFFICIENT_BALANCE` | `Your balance is not enough for this.` | Spendable balance below the fee. Nothing is written | [15] |
| 404 | `CARD_NOT_FOUND` | `We could not find that card.` | Unknown or someone else's id | [10] [14] |
| 401 | `PIN_TOKEN_REQUIRED` | `Missing X-Pin-Token` | No PIN token: ask for the PIN, then retry | [03] |
| 400 | `IDEMPOTENCY_KEY_REQUIRED` | `Idempotency-Key header required for this endpoint` | App bug: always send one | [04] |

Create can also return the Anchor money errors shared with bill payments. These were
**not captured on `/cards`**: the codes and strings below are copied from the mapper the
endpoint reuses (`anchor_purchase_http_error` in `app/api/v1/endpoints/bills.py`, messages
in `app/services/anchor_money_errors.py` and `user_access_errors.py`), which is verified
live on `/bills/airtime` in `docs/fe-integration-guide-anchor-money-out.md`.

| Status | `code` | Exact `message` | When, for cards |
|---|---|---|---|
| 503 | `PAYMENTS_UNAVAILABLE` | `Payments are paused for a moment. No money left your account. Please try again shortly.` | Anchor payments paused. Nothing is written |
| 403 | `ACCOUNT_FROZEN` | `Your account is on hold. Please contact support.` | Anchor refused the fee (frozen). Card `failed`, nothing taken |
| 422 | `PAYMENT_DECLINED` | `This payment could not go through. No money left your account.` | Anchor declined the fee. Card `failed`, nothing taken |
| 409 | `TX_IN_FLIGHT` | `Transaction is still being processed; retry shortly` | Another payment holds the account. Retry with the same key shortly |
| 403 | `BVN_REQUIRED` | `Verify your BVN to use your balance. Your money is safe.` | Balance frozen until BVN |
| 409 | `BALANCE_MOVING` | `We are moving your balance to your new account. This usually takes a few minutes.` | Migration credit still moving |
| 423 | `ACCOUNT_RESTRICTED` | `Some actions on your account are limited. You can still receive money. Please contact support.` | Restricted between the check and the fee (normally `account_restricted` in `reasons` first) |
| 503 | `CARD_PROVIDER_UNAVAILABLE` | `Cards are not available right now. Please try again later.` | Cards not offered to this user right now (the `unavailable` reason) |

`PAYMENTS_UNAVAILABLE` was also seen live on `/cards` during the first capture run (when
the scratch Anchor rollout was still `staff`); the run in the folder is the corrected one.

## Field-nesting traps

- **`GET /cards` nests the card** under `data.card`; **`POST /cards` and `GET /cards/{id}`
  return it as `data` itself**. Parse both into the same model.
- **`card` is `null`** when the user never had one, **not absent**. After a failure the
  latest `failed` card is returned in `data.card` [17] until the user makes a new one.
- **`eligible` describes the user, not the slot.** It stays `true` while the user has an
  active card [08]. Decide "show create" from `eligible && (card == null || card.status == "failed")`.
- `last4` / `masked_pan` / `activated_at` are **present and `null`**, never missing.
- The fee appears in `/transactions` as `type: "card_fee"` with `meta.title` `Virtual card
  fee` and `meta.card_id` [11]. A returned fee is a separate `type: "refund"` row with
  `meta.original_type: "card_fee"` [18]; the original fee row turns `failed`.

## States and polling

| `status` | What the user sees | App does |
|---|---|---|
| `creating` | "Setting up your card" | Poll `GET /cards` |
| `active` | The card | Stop polling |
| `failed` | `message`, plus "Try again" | Stop polling. "Try again" is a new create with a new key |
| `unavailable` | `message` (`Your card is not available right now. Please contact support.`) | No actions on the card (C6) |
| `frozen` | The card, frozen by the user (C6) | Not reachable in C3 |
| `closing`, `closed` | Card closing / closed (C6) | Not reachable in C3 |

Polling while `creating`: every 3 s for the first 30 s, then every 15 s, stop after 35
minutes (the backend gives up at 30 minutes and refunds; its sweeper runs every 2
minutes). A push (`card_ready` or `card_creation_failed`) also arrives; refresh on it.

The `card.created` webhook path was exercised live [19] to [22]: the card went `creating` →
`active` with no app action.

## UX the app must surface

1. **Say the fee before the PIN.** "A ₦1,000 fee will be taken from your balance" (use
   `fee` from `GET /cards`, never a hard coded amount).
2. **A failed card means the money is safe.** Show `message` exactly. While the refund
   settles it says the fee "is on its way back" [16]; once settled, "has been returned";
   when nothing was taken, "No money left your balance. You can try again." The balance
   may take a moment to show the refund: refresh it on the push.
3. **`creating` is not an error.** Do not show a spinner that can time out at 30 s and say
   "failed": the card can take minutes. Leave the screen and come back later is fine.
4. **Never show or log a full card number.** The API never sends one; the full details
   come only through Anchor's secure view (C7).
5. **Account on hold:** `unavailable` copy is neutral on purpose. Do not add reasons.

## Verification table

| Behaviour | Status |
|---|---|
| Flag off → 403 `FEATURE_DISABLED` | verified live [01] |
| Eligible, no card | verified live [02] |
| Not eligible (`tier`) on GET and create | verified live [12] [13] |
| Reasons `wallet_not_anchor`, `account_restricted`, `unavailable` | unit tests only |
| Create → 202 `active` | verified live [05] |
| Same key → same body, one fee | verified live [06], unit test |
| Second card → 409 | verified live [07] |
| Fee in history | verified live [11] |
| Insufficient balance → 402, nothing written | verified live [15] |
| Anchor refuses → 202 `failed`, fee `failed`, refund row `processing` | verified live [16] to [18] |
| Refund settled → "has been returned" | unit test only (the refund settles through the book transfer worker, not running in the capture) |
| PENDING → `creating` → `card.created` → `active` | verified live [19] to [22] |
| Gave up after 30 minutes → `failed`, refund, Anchor card cancelled | unit test only (30 minute timer) |
| Other user's card → 404 | verified live [14] |
| No card data in any response | verified live (all captures), unit test |
| `ACCOUNT_FROZEN`, `PAYMENT_DECLINED`, `TX_IN_FLIGHT`, `BVN_REQUIRED`, `BALANCE_MOVING`, `ACCOUNT_RESTRICTED` on create | unit tests and code only; strings shared with bills (verified live there) |
| `PAYMENTS_UNAVAILABLE` on create | seen live on `/cards` in a first run, not in the committed captures |
| Pushes `card_ready`, `card_creation_failed` | unit tests only (push copy in the SOP) |
