# FE integration guide: virtual cards (naira, Anchor)

> **Status (2026-12-10): create (Task C3), add money and move it back (Task C4), card
> payments (Task C5), freeze and close (Task C6), the card details reveal (Task C7).**
> "Report a problem" is added by Task C8, and this guide grows with it. Creating a card and adding money are behind the `cards_enabled` flag (off by default); a holder can always see the card and move money back.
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
| POST | `/api/v1/cards/{id}/fund` | Add money from the balance to the card (C4) | `X-Pin-Token`, `Idempotency-Key`; `X-Step-Up-Token` on a resend after 428 |
| POST | `/api/v1/cards/{id}/unfund` | Move money from the card back to the balance (C4) | `Idempotency-Key` only (no PIN) |
| GET | `/api/v1/cards/{id}/payments` | The card's payments, newest first (C5). Query `limit` (1 to 50, default 20), `cursor` | none |
| POST | `/api/v1/cards/{id}/freeze` | Freeze the card (C6) | none (no PIN) |
| POST | `/api/v1/cards/{id}/unfreeze` | Unfreeze a card the user froze (C6) | `X-Pin-Token` |
| DELETE | `/api/v1/cards/{id}` | Close the card: money on it comes back to the balance first (C6) | `X-Pin-Token` |
| POST | `/api/v1/cards/{id}/reveal` | A 5 minute token to show the full card details through Anchor (C7) | `X-Pin-Token` minted in the last 60 s, used once |

### GET /api/v1/cards

Before any card [02]:

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "eligible": true,
    "reasons": [],
    "fee": "1000.00",
    "monthly_limit": "200000.00",
    "min_funding": "100.00",
    "card": null
  },
  "error": null,
  "request_id": "a13e209197bd4d1599efd82b0811b21e"
}
```

Not eligible (tier 1 user) [12]:

```json
"data": {
  "enabled": true,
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
| `cards_disabled` | Cards are switched off (`enabled: false`); always first in the list | No create, no add money. Show a holder's card so they can move money back; hide the tab for everyone else |

Only `tier` was captured live [12]. The other three come from the service code and its
unit tests (`tests/services/test_card_service.py`), not a live capture.

With a card [08]: same shape, `card` filled (see "The card object").

**Cards switched off (Task C4).** `GET /cards` still answers 200, with `enabled: false`.
No card [01] [46]:

```json
"data": {
  "enabled": false,
  "eligible": false,
  "reasons": ["cards_disabled"],
  "fee": "1000.00",
  "monthly_limit": "200000.00",
  "min_funding": "100.00",
  "card": null
}
```

A user who already holds a card still gets it [42], with its balance, so they can see and
move their money back. Only a live card is shown while off (a failed one is not):

```json
"data": {
  "enabled": false,
  "eligible": false,
  "reasons": ["cards_disabled"],
  "fee": "1000.00",
  "monthly_limit": "200000.00",
  "min_funding": "100.00",
  "card": {
    "id": "00000000-0000-0000-0000-c00000000008",
    "status": "active",
    "frozen_by_user": false,
    "last4": "5701",
    "masked_pan": "506099******5701",
    "currency": "NGN",
    "balance": "4000.00",
    "spent_this_month": "0.00",
    "monthly_limit": "200000.00",
    "monthly_funding_left": "196000.00",
    "created_at": "2026-12-10T16:50:17.613193+00:00",
    "activated_at": "2026-12-10T16:50:17.665866+00:00",
    "message": null
  }
}
```

`GET /cards/{id}` also stays open for the user's own card [43]; moving money back works
[44]; creating [47] and adding money [45] answer 403 `FEATURE_DISABLED`.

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

### POST /api/v1/cards/{id}/fund (Task C4)

Body: `{"amount": "5000"}` (naira, a string or number with at most 2 decimals, above 0).
Headers: `X-Pin-Token`, `Idempotency-Key`.

Anchor answered at once [23]:

```json
{
  "success": true,
  "data": {
    "transfer": {
      "id": "85239e23-497b-402c-9b13-daf9808adee2",
      "reference": "202612101743TMP94fe8b1TQWWNB1Z4",
      "direction": "fund",
      "amount": "5000.00",
      "status": "completed",
      "created_at": "2026-12-10T16:43:49.732299+00:00",
      "completed_at": "2026-12-10T16:43:49.745690+00:00",
      "message": null
    },
    "card": {
      "id": "00000000-0000-0000-0000-c00000000004",
      "status": "active",
      "frozen_by_user": false,
      "last4": "0601",
      "masked_pan": "506099******0601",
      "currency": "NGN",
      "balance": "5000.00",
      "spent_this_month": "0.00",
      "monthly_limit": "200000.00",
      "monthly_funding_left": "195000.00",
      "created_at": "2026-12-10T16:43:49.560424+00:00",
      "activated_at": "2026-12-10T16:43:49.617849+00:00",
      "message": null
    }
  },
  "error": null,
  "request_id": "28d6f24ad26744cca5f81635ed75bc1f"
}
```

The same `Idempotency-Key` again returns the same body and moves nothing [24].

Anchor still working on it [35] (`transfer.status` `pending`, `completed_at` `null`, the
card `balance` not yet changed):

```json
"transfer": {
  "id": "835ec2cc-3f86-4f00-a395-d691ca54025b",
  "reference": "202612101743TMPae96de5DTBD9GD4V",
  "direction": "fund",
  "amount": "3000.00",
  "status": "pending",
  "created_at": "2026-12-10T16:43:53.280309+00:00",
  "completed_at": null,
  "message": null
},
"card": { "...": "...", "balance": "0.00", "monthly_funding_left": "197000.00" }
```

A `cardTransfer.completed` webhook then finished it with no app action [38]; the card then
showed the money [39]. Anchor failing the move is an error, not a 202 [40]:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "CARD_FUNDING_FAILED",
    "message": "We could not add money to your card. Nothing left your balance.",
    "details": null
  },
  "request_id": "f5816d64a0ae4896b511b606c3bc9653"
}
```

The history then holds a `card_funding` row with `status: "failed"` [41].

**Step up (428).** Adding money goes through the same checkpoint as every send: the
user's own Night Shield and Large amount check, and admin holds. With the Large amount
check on at ₦2,000, adding ₦2,500 gave [34]:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "STEP_UP_REQUIRED",
    "message": "Confirm it is you to continue with this transfer.",
    "details": {
      "step_up_id": "dUF4SNweh4FHLYXnUV9N2IV1lBssJXdDx9JMSBC8hzE",
      "methods": ["dojah_liveness"],
      "reason": "large_amount",
      "expires_in": 600,
      "expires_at": "2026-12-10T16:53:50.221780+00:00"
    }
  },
  "request_id": "e84957ed4fb34e80aa90e82aee6cd734"
}
```

Run the face check with `step_up_id` (the flow every send already uses), then resend
**the same request** with `X-Step-Up-Token` and **the same `Idempotency-Key`**. The resend
after a passed check was not captured here (it needs the Dojah widget); it is the shared
gate contract, verified on the other rails in the N18 guide.

### POST /api/v1/cards/{id}/unfund (Task C4)

Body: `{"amount": "2000"}`. Headers: `Idempotency-Key` only: moving money back to the
balance needs **no PIN** [30]. It also works while `cards_enabled` is off, so a user can
always empty a card (plan section 9) [44]; adding money then answers 403
`FEATURE_DISABLED` [45]. The answer has the same shape as fund, with `"direction": "unfund"` [30]:

```json
"transfer": {
  "id": "4c082000-0006-4b37-9743-8deb8621e95d",
  "reference": "202612101743TMP94fe8bJAZ5BJFQQJ",
  "direction": "unfund",
  "amount": "2000.00",
  "status": "completed",
  "created_at": "2026-12-10T16:43:49.877475+00:00",
  "completed_at": "2026-12-10T16:43:49.886531+00:00",
  "message": null
},
"card": { "...": "...", "balance": "3000.00", "monthly_funding_left": "195000.00" }
```

More than the card holds [31]:

```json
"error": {
  "code": "INSUFFICIENT_BALANCE",
  "message": "Your card balance is not enough for this.",
  "details": {"card_balance": "3000.00"}
}
```

Both moves show in `/transactions` [32] as `type: "card_funding"` (`meta.title` `Added
to virtual card`) and `type: "card_unfunding"` (`meta.title` `Moved from virtual card`),
each with `meta.card_id` and `meta.last4`.

### GET /api/v1/cards/{id}/payments (Task C5)

What was spent on the card, newest first. Payments reach us from Anchor by webhook; the
app never creates them. Open while cards are switched off, like the card itself.

First page, `?limit=3` [49]:

```json
{
  "success": true,
  "data": {
    "payments": [
      {
        "id": "011d42fa-0805-484c-bebc-3278ff38c0e4",
        "status": "refunded",
        "amount": "1000.00",
        "amount_settled": "1000.00",
        "amount_refunded": "500.00",
        "amount_reversed": null,
        "spent": "500.00",
        "currency": "NGN",
        "merchant_name": "JUMIA",
        "merchant_category_code": "4899",
        "merchant_country": "NG",
        "decline_reason": null,
        "transaction_date": "2026-12-10T16:59:09.548186+00:00"
      },
      {
        "id": "dcc5704f-320e-4d5e-8ae6-7b2bc960e726",
        "status": "declined",
        "amount": "9000.00",
        "amount_settled": null,
        "amount_refunded": null,
        "amount_reversed": null,
        "spent": "0.00",
        "currency": "NGN",
        "merchant_name": "STEAM",
        "merchant_category_code": "5815",
        "merchant_country": "NG",
        "decline_reason": "Insufficient funds",
        "transaction_date": "2026-12-10T16:59:09.535856+00:00"
      },
      {
        "id": "0360b3a3-4e09-4e86-a13f-986aa65cf0df",
        "status": "settled",
        "amount": "2000.00",
        "amount_settled": "2000.00",
        "amount_refunded": null,
        "amount_reversed": null,
        "spent": "2000.00",
        "currency": "NGN",
        "merchant_name": "SPOTIFY",
        "merchant_category_code": "5815",
        "merchant_country": "NG",
        "decline_reason": null,
        "transaction_date": "2026-12-10T16:59:09.523556+00:00"
      }
    ],
    "next_cursor": "MjAyNi0xMi0xMFQxNjo1OTowOS41MjM1NTYrMDA6MDB8MDM2MGIzYTMtNGUwOS00ZTg2LWExM2YtOTg2YWE2NWNmMGRm"
  },
  "error": null,
  "request_id": "040c78b3fe4047c3a1e95313971ce851"
}
```

Pass `next_cursor` back as `cursor` for the next page [50]; `next_cursor` is `null` on the
last page:

```json
"data": {
  "payments": [
    {
      "id": "6b0d2db6-a021-4ffb-b499-b3fd7c635896",
      "status": "authorized",
      "amount": "1500.00",
      "amount_settled": null,
      "amount_refunded": null,
      "amount_reversed": null,
      "spent": "1500.00",
      "currency": "NGN",
      "merchant_name": "NETFLIX.COM",
      "merchant_category_code": "5815",
      "merchant_country": "US",
      "decline_reason": null,
      "transaction_date": "2026-12-10T16:59:09.506956+00:00"
    }
  ],
  "next_cursor": null
}
```

A cursor the server did not give answers 422 `INVALID_CURSOR` [51]; another user's card
404 `CARD_NOT_FOUND` [53].

The card after those payments [52] (₦10,000 added; ₦1,500 held, ₦2,000 settled, ₦1,000
settled then ₦500 refunded, ₦9,000 declined):

```json
"balance": "6000.00",
"spent_this_month": "4000.00",
```

### POST /api/v1/cards/{id}/freeze and /unfreeze (Task C6)

No body. Both answer **200 with the card as `data`** (like `GET /cards/{id}`), and both
work while `cards_enabled` is off (plan section 9). Freeze needs **no PIN** (stopping a
card is one tap) [54]; a second freeze is a no op and answers the same card [56]:

```json
"data": {
  "id": "00000000-0000-0000-0000-c00000000010",
  "status": "frozen",
  "frozen_by_user": true,
  "last4": "4901",
  "masked_pan": "506099******4901",
  "currency": "NGN",
  "balance": "3000.00",
  "spent_this_month": "0.00",
  "monthly_limit": "200000.00",
  "monthly_funding_left": "197000.00",
  "created_at": "2026-12-10T17:18:30.587106+00:00",
  "activated_at": "2026-12-10T17:18:30.628915+00:00",
  "message": null
}
```

Adding money to a frozen card answers 409 `CARD_NOT_ACTIVE` [55]; moving money back
still works (C4). Unfreeze lets money move again, so it needs the PIN token: without it
401 `PIN_TOKEN_REQUIRED` [57], with it 200 and `"status": "active"`, `"frozen_by_user":
false` [58].

**A card we hold** (`status: "unavailable"`, the user's account is limited) answers every
action with 423 and the neutral text, freeze [65], unfreeze [64] and close [66] alike:

```json
"error": {
  "code": "CARD_UNAVAILABLE",
  "message": "Your card is not available right now. Please contact support.",
  "details": null
}
```

`GET /cards/{id}` shows it as `"status": "unavailable"` with that sentence in `message`
[63]; `GET /cards` also lists `account_restricted` in `reasons` and `eligible: false` [67].

### DELETE /api/v1/cards/{id} (Task C6)

Headers: `X-Pin-Token`. No body. **202 with the card as `data`, `"status": "closing"`**
[59]. Closing is a background job: money on the card comes back to the balance first (a
`card_unfunding` row in `/transactions` and the `card_unfunded` push), then the card is
cancelled at Anchor. Repeating the call while closing answers 202 again. Any other action
on a closing card answers 409 `CARD_NOT_ACTIVE` [60].

After the close, `GET /cards/{id}` answers `"status": "closed"`, `"balance": "0.00"` [61],
and `GET /cards` answers `"card": null` with `eligible: true` [62]: the user can create a
new card (with a new fee).

### Account deletion with a card (Task C6)

`DELETE /api/v1/users/me` (and the web deletion form) now also refuses while the card
holds money [68]:

```json
"error": {
  "code": "CARD_NOT_EMPTY",
  "message": "Move the money on your virtual card to your balance before deleting your account.",
  "details": null
}
```

With an empty card it answers 204 as before and the card starts closing at once [69].
`CARD_BUSY` (409, `Your virtual card is busy. Please try again in a few minutes.`) is
answered while the card is being created, closing with money still on it, or when we
cannot read the card at Anchor (unit tests only).

### POST /api/v1/cards/{id}/reveal (Task C7)

Shows the full card number, expiry and CVV. **Our API never sends them.** It gives the app
a short lived token; the app sends that token straight to Anchor's secure card details
endpoint and shows what Anchor returns.

Headers: `X-Pin-Token`, **fresh and unused**. No body. Behind `cards_enabled`. 200 [70]:

```json
"data": {
  "reveal_token": "PLACEHOLDER-REVEAL-TOKEN",
  "expires_at": "2026-12-10T17:33:48.100912+00:00",
  "expires_in_seconds": 300,
  "details_url": "https://cards.fake-anchor.test/api/v1/cards/details"
}
```

The answer carries `Cache-Control: no-store` [70]. In the capture the token is replaced by
a placeholder and `details_url` is the fake client's; on staging and live it is Anchor's
URL for the environment. **Call `details_url` with the token exactly as Anchor's docs say**
(the request shape is Anchor's, not ours; we have not exercised it, see the verification
table).

The PIN token rules are stricter here than for money moves:

- **It must be minted in the last 60 seconds.** The usual 5 minute PIN window does not
  apply: always ask for the PIN (or biometrics) right before "Show card details", then
  call reveal at once.
- **It works once.** A second reveal with the same token answers 401 `PIN_TOKEN_STALE`
  [71]. A money move can still use the same token inside its window.
- Without one: 401 `PIN_TOKEN_REQUIRED` [72].

Only an `active` card can be revealed: a frozen card answers 409 `CARD_NOT_ACTIVE` [73]; a
card we hold 423 `CARD_UNAVAILABLE`; someone else's card 404 `CARD_NOT_FOUND` [74]. At most
**5 reveals an hour** per user (429 `CARD_REVEAL_LIMIT`); a refused or failed attempt does
not use one up.

## The payment object (Task C5)

| Field | Type | Notes |
|---|---|---|
| `id` | UUID string | Our id for the payment |
| `status` | string | Anchor's status, lower case: `authorized` (held, not final), `settled`, `declined`, `voided`, `reversed`, `refund_requested`, `refunded`. Show an unknown one as "Processing" |
| `amount` | money string | What the merchant asked for |
| `amount_settled`, `amount_refunded`, `amount_reversed` | money string or `null` | `null` until that happens |
| `spent` | money string | What it costs the user now: held or settled, less refunds and reversals; `0.00` when declined or voided. Show this as the line amount |
| `currency` | string or `null` | `NGN` in captures |
| `merchant_name`, `merchant_category_code`, `merchant_country` | string or `null` | As Anchor sends them |
| `decline_reason` | string or `null` | Anchor's words, digits removed. Show only for `declined` |
| `transaction_date` | ISO 8601 | When the payment was made |

## The transfer object (Task C4)

| Field | Type | Notes |
|---|---|---|
| `id` | UUID string | Our id for this move |
| `reference` | string | The `/transactions` row's `reference` (same value) |
| `direction` | string | `fund` (balance to card) or `unfund` (card to balance) |
| `amount` | money string | Two decimals |
| `status` | string | `completed`, `pending`; `failed` only ever inside history, a failed move answers 422 |
| `created_at` | ISO 8601 | |
| `completed_at` | ISO 8601 or `null` | `null` while `pending` |
| `message` | string or `null` | Set only when `failed` |

## The card object

| Field | Type | Notes |
|---|---|---|
| `id` | UUID string | Our card id (not Anchor's) |
| `status` | string | `creating`, `active`, `frozen`, `failed`, `unavailable`, `closing`, `closed` |
| `frozen_by_user` | bool | The user's own freeze (C6). Always `false` in C3 |
| `last4` | string or `null` | `null` until Anchor has made the card |
| `masked_pan` | string or `null` | BIN and last 4 only, e.g. `506099******8301` |
| `currency` | string | `NGN` |
| `balance` | money string | The card's own balance, as Anchor last reported it. Refreshed after every finished move |
| `spent_this_month` | money string | Card payments this month, Lagos time: held plus settled, less refunds and reversals [52] |
| `monthly_limit` | money string | Most that can be moved onto the card in a month |
| `monthly_funding_left` | money string | What is left of that this month. Pending and finished fundings count; moving money back does not give it back [30] |
| `created_at`, `activated_at` | ISO 8601 or `null` | `activated_at` is `null` until `active` |
| `message` | string or `null` | Text to show as is, for `failed` and `unavailable` only |

**Money is a string with two decimals.** Never parse it as a float for display.

## Errors the app must handle

| Status | `code` | Exact `message` | When | Capture |
|---|---|---|---|---|
| 403 | `FEATURE_DISABLED` | `Virtual cards are not available yet.` | Flag off: create and add money only. Reading and moving money back stay open (Task C4) | [45] [47] |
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

**Add money and move back (Task C4), captured:**

| Status | `code` | Exact `message` | When | Capture |
|---|---|---|---|---|
| 401 | `PIN_TOKEN_REQUIRED` | `Missing X-Pin-Token` | Fund without a PIN token | [25] |
| 422 | `AMOUNT_TOO_LOW` | `This amount is below the smallest amount you can add to your card.` | Below `min_funding`; `details.min_funding` | [26] |
| 402 | `INSUFFICIENT_BALANCE` | `Your balance is not enough for this.` | Fund: spendable balance too low (holds, savings pockets and money already on its way out are not spendable) | [27] |
| 422 | `CARD_MONTHLY_LIMIT` | `This is more than you can add to your card this month.` | `details.monthly_funding_left` | [28] |
| 402 | `INSUFFICIENT_BALANCE` | `Your card balance is not enough for this.` | Unfund: more than the card holds; `details.card_balance` | [31] |
| 404 | `CARD_NOT_FOUND` | `We could not find that card.` | Someone else's card | [33] |
| 428 | `STEP_UP_REQUIRED` | `Confirm it is you to continue with this transfer.` | The user's Night Shield or Large amount check | [34] |
| 422 | `CARD_FUNDING_FAILED` | `We could not add money to your card. Nothing left your balance.` | Anchor failed the move | [40] |

**Add money and move back, not captured** (unit tests and the code; strings copied from
`app/services/card_errors.py`, `app/services/p2p_errors.py` and
`app/services/transaction_gate.py`):

| Status | `code` | Exact `message` | When |
|---|---|---|---|
| 422 | `TRANSFER_LIMIT_EXCEEDED` | `You can send ₦{remaining} more today.` (or the daily limit reached text) | Adding money counts toward the daily sending limit (decision C8); `details.limit`, `details.remaining`. Note the code is `TRANSFER_LIMIT_EXCEEDED`, not the plan's `LIMIT_EXCEEDED` |
| 422 | `BALANCE_LIMIT` | `Your balance and card together are above your account limit. Upgrade your account to add more.` | Balance plus card above the tier limit (decision C9); `details.limit` |
| 409 | `CARD_NOT_ACTIVE` | `This card cannot be used right now.` | Fund on a card that is not `active` or that the user froze; unfund on a card still `creating`, `closing` or `closed` |
| 423 | `CARD_UNAVAILABLE` | `Your card is not available right now. Please contact support.` | Card held by us, or the account is restricted. Neutral on purpose |
| 409 | `CARD_BUSY` | `Another card request is in progress. Please try again in a moment.` | Another money move of this user is running; retry with the same key |
| 422 | `CARD_UNFUNDING_FAILED` | `We could not move money back to your balance. Your card balance has not changed.` | Anchor failed the move back |
| 503 | `CARD_PROVIDER_UNAVAILABLE` | `Cards are not available right now. Please try again later.` | We could not read the card's balance at Anchor; nothing is written |
| 423 | `TRANSFER_UNDER_REVIEW` | `This transfer is paused for a moment. Nothing has left your wallet. We will tell you when you can try again.` | An admin hold (shared gate) |
| 423 | `STEP_UP_LOCKED` | `Too many checks did not go through. Please try again in 30 minutes.` | Shared gate |
| 422 | `TRANSFER_NOT_ALLOWED` | `This transfer cannot be completed. Please contact support.` | Shared gate |
| 503 | `PAYMENTS_UNAVAILABLE` | `Payments are paused for a moment. No money left your account. Please try again shortly.` | Anchor money out paused |
| 423 | `ACCOUNT_RESTRICTED` and the other spend lock answers | as on every send | Shared with P2P |

**Freeze, unfreeze, close and account deletion (Task C6), captured:**

| Status | `code` | Exact `message` | When | Capture |
|---|---|---|---|---|
| 409 | `CARD_NOT_ACTIVE` | `This card cannot be used right now.` | Add money to a frozen card; freeze or unfreeze a closing card | [55] [60] |
| 401 | `PIN_TOKEN_REQUIRED` | `Missing X-Pin-Token` | Unfreeze or close without a PIN token | [57] |
| 423 | `CARD_UNAVAILABLE` | `Your card is not available right now. Please contact support.` | Freeze, unfreeze or close a card we hold | [64] [65] [66] |
| 409 | `CARD_NOT_EMPTY` | `Move the money on your virtual card to your balance before deleting your account.` | Account deletion while the card holds money | [68] |

**Not captured** (unit tests; strings from `app/services/card_errors.py` and
`account_deletion_service.CARD_DELETION_ERRORS`):

| Status | `code` | Exact `message` | When |
|---|---|---|---|
| 409 | `UNFREEZE_REFUSED` | `We could not unfreeze your card right now. Please contact support.` | Anchor kept the card frozen. The card stays frozen |
| 503 | `CARD_PROVIDER_UNAVAILABLE` | `Cards are not available right now. Please try again later.` | Anchor did not answer a freeze or unfreeze; nothing changed |
| 409 | `CARD_BUSY` (account deletion) | `Your virtual card is busy. Please try again in a few minutes.` | Card being created, closing with money on it, or unreadable at Anchor |
| 423 | `CARD_UNAVAILABLE` | as above | Close or unfreeze by a user whose account was limited a moment ago (before the card shows `unavailable`) |

**Card details reveal (Task C7), captured:**

| Status | `code` | Exact `message` | When | Capture |
|---|---|---|---|---|
| 401 | `PIN_TOKEN_STALE` | `Enter your PIN again to see your card details.` | PIN token older than 60 s, or already used for a reveal | [71] |
| 401 | `PIN_TOKEN_REQUIRED` | `Missing X-Pin-Token` | No PIN token | [72] |
| 409 | `CARD_NOT_ACTIVE` | `This card cannot be used right now.` | Card frozen, creating or closing | [73] |
| 404 | `CARD_NOT_FOUND` | `We could not find that card.` | Someone else's card | [74] |

**Not captured** (unit tests; strings from `app/services/card_errors.py`):

| Status | `code` | Exact `message` | When |
|---|---|---|---|
| 429 | `CARD_REVEAL_LIMIT` | `You have viewed your card details too many times. Please try again later.` | More than 5 reveals in an hour |
| 423 | `CARD_UNAVAILABLE` | `Your card is not available right now. Please contact support.` | Card held by us, or the account is restricted |
| 503 | `CARD_PROVIDER_UNAVAILABLE` | `Cards are not available right now. Please try again later.` | Anchor did not give a token. Does not count toward the 5 |
| 403 | `FEATURE_DISABLED` | `Virtual cards are not available yet.` | Flag off |

**Card payments (Task C5), captured:**

| Status | `code` | Exact `message` | When | Capture |
|---|---|---|---|---|
| 422 | `INVALID_CURSOR` | `This list could not be loaded. Please refresh and try again.` | `cursor` not one the server gave | [51] |
| 404 | `CARD_NOT_FOUND` | `We could not find that card.` | Another user's card | [53] |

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
- **Fund and unfund return `data.transfer` and `data.card` side by side**, unlike create
  (card as `data`). The card in that answer already shows the new balance.
- **A failed fund or unfund is a 422 error**, not a 202 with `status: "failed"`. The
  failed move is still in `/transactions` [41].
- **Pending money is not shown as set aside by `GET /wallet`.** While a fund is `pending`
  [35], `GET /wallet` still says `available_balance: "9000.00"` [37], but only 6,000 can be
  spent: other payments are refused with `INSUFFICIENT_BALANCE` until Anchor answers.
  Show the pending fund on the card screen and refresh the wallet on the push.
- **Card payments are not in `/transactions`.** They live under
  `GET /cards/{id}/payments` only: the money left the balance when the card was funded
  (that is the `card_funding` row), so a payment there would count it twice.
- **`next_cursor` is present and `null`** on the last page, never missing.
- **Reveal returns `data` with exactly four keys** (`reveal_token`, `expires_at`,
  `expires_in_seconds`, `details_url`), never the card. Do not cache the answer or the
  token, and do not log either.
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
| `frozen` | The card with a "Frozen" badge and "Unfreeze" | Stop polling [54] |
| `closing` | "Closing your card" | Poll `GET /cards/{id}` every 5 s for a minute, then every 30 s, until `closed` [59] |
| `closed` | Card gone; "Get a virtual card" again (`GET /cards` has `card: null`) | Stop polling [61] [62] |

Polling while `creating`: every 3 s for the first 30 s, then every 15 s, stop after 35
minutes (the backend gives up at 30 minutes and refunds; its sweeper runs every 2
minutes). A push (`card_ready` or `card_creation_failed`) also arrives; refresh on it.

The `card.created` webhook path was exercised live [19] to [22]: the card went `creating` →
`active` with no app action.

**Card payments** (Task C5): there is no push for a card payment yet. Refresh the
payments list and `GET /cards/{id}` when the card screen opens and on pull to refresh.
An `authorized` payment can become `settled`, `voided` or `reversed` later; the row keeps
its `id`, so update it in place.

**A `pending` fund or unfund** (Task C4): show "Adding ₦X to your card" on the card
screen. Refresh `GET /cards/{id}` and `GET /wallet` on the push (`card_funded`,
`card_funding_failed`, `card_unfunded`, `card_unfunding_failed`), or poll `GET
/cards/{id}` every 5 s for a minute, then every 30 s. The backend looks every minute; a
move whose answer was lost stays set aside until Anchor confirms it (ops is alerted after
an hour), so the app must not tell the user it failed on its own.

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
5. **Account on hold:** `unavailable` copy is neutral on purpose. Do not add reasons, and
   hide Freeze, Unfreeze, Add money, Move to balance and Close for an `unavailable` card.
6. **Adding money counts toward the daily sending limit and the monthly card limit;
   moving it back counts toward neither.** Show `monthly_funding_left` in the add money
   sheet ("You can add up to ₦X more this month.").
7. **Moving money back never needs a PIN** and works even when the card is frozen by the
   user. A card held by us (`unavailable`) cannot be emptied by the user.
8. **A failed move: show the `message` as is** ("Nothing left your balance" / "Your card
   balance has not changed"). It is true: nothing moved.
9. **An `authorized` payment is held, not final.** Show it as "Pending" with its amount;
   it counts in `spent_this_month` and is already off the card balance.
10. **A refund shows on the same line.** Show `spent` as the amount and mention the
    refund ("₦500 refunded"); do not add a second line.
11. **A `declined` payment cost nothing.** Show it greyed with `decline_reason`, `spent`
    is `0.00`.
12. **Freeze is instant and free; tell the user what it does.** "Frozen: payments with this
    card will not go through. You can still move its money to your balance."
13. **Closing is final.** Before `DELETE /cards/{id}` say: "We will move ₦{balance} back to
    your balance and close this card. A new card costs ₦{fee}." Use `balance` and `fee`
    from the API.
14. **Account deletion with a card:** on `CARD_NOT_EMPTY` take the user to the card screen
    ("Move to balance"), not to a dead end.
15. **Card details: PIN every time, then hide them.** Ask for the PIN (or biometrics) on
    every "Show card details" tap, even inside the 5 minute PIN window. Show the details on
    a screen that blocks screenshots, and hide them again after `expires_in_seconds` or when
    the app goes to the background. On `PIN_TOKEN_STALE` ask for the PIN again (do not show
    an error). On `CARD_REVEAL_LIMIT` show the `message` and disable the button.

## Verification table

**Task C7 rows first:**

| Behaviour | Status |
|---|---|
| Reveal 200 with four keys and `Cache-Control: no-store` | verified live [70]; the token is the fake client's random string (Anchor's is a JWT) |
| Same PIN token a second time 401 `PIN_TOKEN_STALE`; no PIN token 401 | verified live [71] [72] |
| Frozen card 409; another user's card 404 | verified live [73] [74] |
| PIN token older than 60 s refused; 5 an hour; failed attempts not counted; flag off 403; Anchor down 503; card frozen while the token was being made | unit tests only (timers and races) |
| `details_url` and the card details call at Anchor | **not verified**: fake client only (no card sandbox, question A2). The app's call to Anchor is untested end to end |

**Task C6 rows:**

| Behaviour | Status |
|---|---|
| Freeze 200 without a PIN, idempotent; fund a frozen card 409 | verified live [54] [55] [56] |
| Unfreeze needs a PIN token, then 200 `active` | verified live [57] [58] |
| Close 202 `closing`, then `closed`, balance back, `GET /cards` `card: null` | verified live [59] to [62]; the close step ran inside the capture server (Celery does not run in the harness); the wallet credit itself is unit tested |
| Card we hold: `unavailable` + neutral `message`, freeze/unfreeze/close 423 | verified live [63] to [67]; the hold itself was set in the scratch DB, the converge that sets it in real life is unit tested only |
| Account deletion refused `CARD_NOT_EMPTY`; empty card closes on deletion | verified live [68] [69] |
| Compliance converge on restrict, suspend, close, reactivate; user freeze kept; failures stored and retried | unit tests only (Celery task after an admin action) |
| `UNFREEZE_REFUSED`, `CARD_BUSY` on deletion, freeze or unfreeze 503 | unit tests only |
| Waiting for held payments, 30 day ops alert, never cancelling on an unknown balance | unit tests only (timers) |
| Freeze, unfreeze and cancel at real Anchor | **not verified**: fake client only (no card sandbox, question A2; cancel with money on the card, question A11) |

| Behaviour | Status |
|---|---|
| Flag off: `GET /cards` 200 `enabled: false`, no card [01] [46], holder still sees the card [42] [43] | verified live |
| Flag off: create and add money → 403 `FEATURE_DISABLED`, move back → 202 | verified live [44] [45] [47] |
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
| Fund → 202 `completed`, card balance updated | verified live [23] |
| Fund same key → same body, moved once | verified live [24], unit test |
| Fund needs PIN token | verified live [25] |
| Fund below minimum, insufficient, monthly limit | verified live [26] [27] [28] |
| Fund another user's card → 404 | verified live [33] |
| Fund step up 428 (Large amount check) | verified live [34]; the resend with `X-Step-Up-Token` not captured (needs the face check) |
| Fund `pending` → `cardTransfer.completed` webhook → card balance | verified live [35] to [39]; the webhook body is shaped like Anchor's docs, the relationship name `cardTransfer` is not documented (question A6) |
| `GET /wallet` does not show a pending fund as set aside | verified live [37] |
| Anchor fails the fund → 422, history row `failed` | verified live [40] [41] |
| Unfund → 202 `completed` without a PIN | verified live [30] |
| Unfund more than the card holds → 402 | verified live [31] |
| Fund and unfund in history | verified live [32] |
| Daily limit, `BALANCE_LIMIT`, `CARD_NOT_ACTIVE`, `CARD_UNAVAILABLE`, `CARD_BUSY`, `CARD_UNFUNDING_FAILED`, admin hold 423 | unit tests and code only |
| A lost answer resolved by reference, absent rule, reopen | unit tests only (timers and lost answers cannot be shown live) |
| Fund and P2P racing cannot overspend | Postgres race test only |
| Pushes `card_funded`, `card_funding_failed`, `card_unfunded`, `card_unfunding_failed` | unit tests only (push copy in the SOP) |
| `cardPayment.*` webhook → confirmed by GET → stored | verified live [48] (signed `cardPayment.authorized`); the other event types unit tested. The body is shaped like Anchor's docs; the relationship name `cardPayment` is not documented (question A6) |
| Payments list, newest first, cursor, last page `null` | verified live [49] [50] |
| `spent` and `spent_this_month` with held, settled, refunded and declined | verified live [49] [50] [52] |
| Bad cursor 422, another user's card 404 | verified live [51] [53] |
| Payments list with the flag off | unit test only |
| `voided`, `reversed`, `refund_requested` statuses | unit tests only (`reversed` in the spend test) |
| Daily reconcile: drift alert, ₦1 tolerance, lost webhook healed | unit tests only (a daily timer) |
| Anchor card transfers and card payments for real | **not verified**: no Anchor card sandbox yet (question A2); fake client only |
