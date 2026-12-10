# FE integration guide: Earn (cashback, referrals, weekly tasks)

The contract for the app's Earn tab (C5). It grows with each backend step; each section says which step shipped it and how far it was verified.

| Step | What the app gets | State |
|---|---|---|
| C2 | Cashback accrues on successful bills into the user's Earn pot | Shipped, **no endpoint yet** |
| C3 | `POST /earn/move`, cashback removed when a bill is refunded | Shipped, verified on the local app (staging below when deployed) |
| C4 | `GET /earn`, `POST /earn/tasks/{id}/claim`, referral milestones | Not shipped |

## C2: what changes for the app

Nothing the app can call yet. From C2, when `CASHBACK_ENABLED` is on for an environment, each successful airtime, data, electricity or cable bill may add cashback to the user's Earn pot. The pot is not part of the wallet balance and the wallet balance does not change. There is no response field, push or history row for it in this step: the first time the app sees cashback is `GET /earn` (C4).

Facts the Earn tab design can rely on (from the engine, not from a capture):
- Cashback is never more than the rule line says, and is often less: each bill's cashback is capped at half of what our provider pays us on it. Do not compute or promise cashback in the app; show what `GET /earn` returns.
- Airtime and data share one daily cap (₦200 by default).
- Card cashback is off.

## C3: Move to balance

**When:** the user taps **Move to balance** on the Earn header. Everything in the pot (cashback, referral, bonus) moves at once as **one** transaction. There is no partial move and no PIN: the money only goes into the user's own balance.

`POST /api/v1/earn/move`. Auth: bearer token (full auth gates). **`Idempotency-Key` header required** (a fresh UUID per tap; reuse it on a network retry). No body.

Success, 200 (`captures/05-move-success.json`, verbatim):
```json
{
  "success": true,
  "data": {
    "reference": "202612100948TMPd0d718Y76SMAED28",
    "status": "success",
    "amount": "1117.50",
    "count": 3,
    "moved": {
      "cashback": "17.50",
      "referral": "1000.00",
      "bonus": "100.00"
    }
  },
  "error": null,
  "request_id": "34209858460e4f2f8d2e39d5168da3c5"
}
```
- `amount` and every `moved` value are strings with two decimals. `moved` always has all three keys, `"0.00"` when empty.
- `status` is `"success"` for a wallet on the old rail (balance already updated) and **`"processing"` for an Anchor wallet**: the money is on its way, usually within a minute or two, and the bank transfer is retried until it lands. Show "Moving your earnings" and refresh the balance; do not show a failure. The pot is already empty on `GET /earn` while it is processing.
- A replay with the same key returns the same body, same `reference` and same `request_id` (`06-move-replay-same-key.json`).

Errors (verbatim from captures unless marked):

| Status | `error.code` | `error.message` | When | App action |
|---|---|---|---|---|
| 400 | `IDEMPOTENCY_KEY_REQUIRED` | `Idempotency-Key header required for this endpoint` | header missing (`01`) | bug: always send it |
| 409 | `EARN_NOTHING_TO_MOVE` | `You have no earnings to move yet.` | pot empty, including a second tap with a new key after a move (`02`, `07`) | keep the button disabled at ₦0; on this error refresh `GET /earn` |
| 422 | `EARN_WALLET_CAP` | `This would take your balance above your account limit. Upgrade your account to move your earnings.` | the move would pass the KYC balance cap; nothing moved | show the message with the upgrade action. **Not captured live** (needs a wallet at its cap); string copied from `app/api/v1/endpoints/earn.py` |
| 409 | `EARN_MOVE_IN_PROGRESS` | `Your earnings are already moving. Check your balance in a moment.` | same key sent again while the first call is still running | wait and refresh. **Not captured live** (needs two calls inside one request's lifetime); string from the endpoint |
| 409 | `EARN_MOVE_RETRY` | `We could not move your earnings just now. Please try again.` | the wallet was being moved between banking rails at that instant | let the user tap again (new key). **Not captured live**; string from the endpoint |
| 409 | `IDEMPOTENCY_CONFLICT` | `Idempotency key reused with different request` | key reused on another endpoint | bug: new key per tap |

### The history row
One `reward` transaction appears in the history (`08-transaction-detail-earnings-move.json`):
```json
"type": "reward",
"status": "success",
"amount": "1117.50",
"category": null,
"meta": {
  "kind": "earnings_move",
  "count": 3,
  "title": "Earnings moved to balance",
  "by_bucket": {
    "bonus": "100.00",
    "cashback": "17.50",
    "referral": "1000.00"
  }
}
```
**Field trap:** referral rewards paid by the older referral flow are also `type: "reward"`, but carry `meta.referral_id` and no `meta.kind`. Tell them apart by `meta.kind == "earnings_move"`; use `meta.title` for the row title. No push is sent for a move (the user is looking at the result); referral pushes are unchanged.

### When a bill is refunded
- Refunded **before** the move: its cashback leaves the pot silently (the pot total drops on the next `GET /earn`).
- Refunded **after** the move: the cashback is taken back from the balance by a `reward_clawback` transaction, within the hour, once the move has landed and as soon as the free balance covers it (never into a negative balance, and never from money on hold or in a savings pocket) (`10-transaction-detail-cashback-reversed.json`):
```json
"type": "reward_clawback",
"status": "success",
"amount": "17.50",
"category": null,
"meta": {
  "kind": "cashback",
  "title": "Cashback reversed",
  "earning_id": "7e657b05-b92e-443b-b496-c12343f0da7c"
}
```
**UX the app must surface:** show this row as a debit titled from `meta.title`, near the refund it belongs to. Without that title users read it as an unexplained charge. The refund itself is the usual `type: "refund"` row with `meta.original_reference`.

In the local capture the refund and the clawback step ran in process (`09-refund-then-clawback-in-process.json`, with a note): the admin refund endpoint needs a TOTP step up the script does not drive, so the script called the same function it calls. The transaction rows above are live API answers.

### Admin overview (admin console)
`GET /api/v1/admin/overview` gains an `earn` object for the current Lagos month (`12-admin-overview-earn-line.json`):
```json
"earn": {
  "month": "2026-12",
  "cashback_given_ngn": "17.50",
  "cashback_moved_ngn": "17.50",
  "commission_earned_ngn": "70.00",
  "cashback_share_of_commission": 0.25,
  "cashback_alarm_share": 0.5,
  "marketing_paid_ngn": "1100.00",
  "marketing_budget_ngn": "500000.00",
  "alarms": []
}
```
The line to draw is "cashback paid vs commission earned": `cashback_given_ngn` against `commission_earned_ngn`. `cashback_share_of_commission` is `null` when no commission was earned this month. `alarms` holds `"cashback_over_commission_share"` and/or `"marketing_over_budget"` when raised; show them as warnings. Amounts are strings, the two shares are numbers.

## Verification

| Behaviour | Verified live | Notes |
|---|---|---|
| C2 accrual | Not applicable | No endpoint; covered by tests against the real VTPass airtime capture |
| Move: success, replay, empty pot, missing key | Yes, local app | `docs/fe-integration-captures/earn-local/captures/01`, `02`, `05` to `07` |
| Move history row | Yes, local app | `08`, `11` |
| Move on an Anchor wallet (`processing`) | No | Local wallets are on the old rail; staging capture pending. Shape from tests |
| `EARN_WALLET_CAP`, `EARN_MOVE_IN_PROGRESS`, `EARN_MOVE_RETRY` | No | Strings copied from the endpoint; see the error table |
| Cashback removed on refund, clawback row | Partly | Refund and sweep ran in process; the clawback row is a live API answer (`10`) |
| Admin overview `earn` line | Yes, local app | `12` |
| Cashback amounts from real VTPass commission | No (local fake has none) | Staging capture once deployed with `CASHBACK_ENABLED` |
