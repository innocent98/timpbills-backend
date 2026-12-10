# FE integration guide: virtual cards (naira, Anchor)

> **Status (2026-12-10): create (Task C3), add money and move it back (Task C4).** Card
> payments, freeze, the card number reveal and "Report a problem" are added by Tasks C5 to
> C8, and this guide grows with each one. Creating a card and adding money are behind the `cards_enabled` flag (off by default); a holder can always see the card and move money back.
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
| `spent_this_month` | money string | Card payments this month, Lagos time (C5) |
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
5. **Account on hold:** `unavailable` copy is neutral on purpose. Do not add reasons.
6. **Adding money counts toward the daily sending limit and the monthly card limit;
   moving it back counts toward neither.** Show `monthly_funding_left` in the add money
   sheet ("You can add up to ₦X more this month.").
7. **Moving money back never needs a PIN** and works even when the card is frozen by the
   user. A card held by us (`unavailable`) cannot be emptied by the user.
8. **A failed move: show the `message` as is** ("Nothing left your balance" / "Your card
   balance has not changed"). It is true: nothing moved.

## Verification table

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
| Anchor card transfers for real | **not verified**: no Anchor card sandbox yet (question A2); fake client only |
