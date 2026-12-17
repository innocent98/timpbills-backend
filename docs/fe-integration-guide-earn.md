# FE integration guide: Earn (cashback, referrals, weekly tasks)

The contract for the app's Earn tab (C5). It grows with each backend step; each section says which step shipped it and how far it was verified.

**2026-12-14:** referral milestones, cashback line fields and the invite amounts changed. `docs/fe-integration-guide-rewards.md` replaces what this guide says about `referral.milestones[]` and the milestone amounts.

| Step | What the app gets | State |
|---|---|---|
| C2 | Cashback accrues on successful bills into the user's Earn pot | Shipped, **no endpoint yet** |
| C3 | `POST /earn/move`, cashback removed when a bill is refunded | Shipped, verified on the local app (staging below when deployed) |
| C4 | `GET /earn`, `POST /earn/tasks/{id}/claim`, referral milestones, referral transfer rule | Shipped, verified on the local app (staging below when deployed) |

> **From 2026-12-17 the qualifying rule covers money sent as well as bills** (migration
> `202701010001`). The referral text in the captures below is the older bills only wording.
> The new wording comes from `reward_settings._qualifies` and was not captured live.
> Response shapes are unchanged: show the server's text as it comes.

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
    "reference": "202612101004TMP684942946J20G8BA",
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
  "request_id": "eda9bbb3ec4f4f53801aa759e0b1147b"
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
  "earning_id": "55f0b48e-84b8-4b68-87ae-ca4303c73260"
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
  "commission_earned_ngn": "35.00",
  "cashback_share_of_commission": 0.5,
  "cashback_alarm_share": 0.5,
  "marketing_paid_ngn": "1100.00",
  "marketing_budget_ngn": "500000.00",
  "alarms": []
}
```
The line to draw is "cashback paid vs commission earned": `cashback_given_ngn` against `commission_earned_ngn`. `cashback_share_of_commission` is `null` when no commission was earned this month. `alarms` holds `"cashback_over_commission_share"` and/or `"marketing_over_budget"` when raised; show them as warnings. Amounts are strings, the two shares are numbers.

## C4: the Earn tab (`GET /earn`) and weekly tasks

### `GET /earn`: the whole screen in one call

**When:** the user opens the Earn tab, comes back to it (focus), pulls to refresh, and after every move or claim. There is no need to poll: nothing on this screen changes faster than the hourly Earn sweep, except through the user's own actions.

`GET /api/v1/earn`. Auth: bearer token (full auth gates). No body. Rate limit 60 a minute per user.

200 before any task is done (`captures/13-earn-view-before-tasks.json`, verbatim):
```json
{
  "success": true,
  "data": {
    "totals": {
      "cashback": "0.00",
      "referral": "0.00",
      "bonus": "0.00",
      "total": "0.00"
    },
    "can_move": false,
    "cashback_enabled": true,
    "cashback_lines": [
      {
        "service": "airtime_data",
        "text": "Airtime and data: up to 2% of what you pay, up to ₦200 a day."
      },
      {
        "service": "electricity",
        "text": "Electricity: up to ₦50 on each token of ₦5,000 or more."
      },
      {
        "service": "cable",
        "text": "Cable TV: up to 1% on each renewal."
      },
      {
        "service": "all",
        "text": "Paid into Earn when the payment succeeds. Removed if it is reversed or refunded."
      }
    ],
    "referral": {
      "enabled": true,
      "code": "4GGPKK",
      "invited": 0,
      "joined": 0,
      "per_friend": "100.00",
      "friend_gets": "50.00",
      "earned_total": "0.00",
      "milestones": [
        {
          "count": 1,
          "reward": "100.00",
          "reached": false,
          "bonus": false,
          "paid": false
        },
        {
          "count": 3,
          "reward": "3000.00",
          "reached": false,
          "bonus": true,
          "paid": false
        },
        {
          "count": 5,
          "reward": "5000.00",
          "reached": false,
          "bonus": true,
          "paid": false
        },
        {
          "count": 10,
          "reward": "15000.00",
          "reached": false,
          "bonus": true,
          "paid": false
        }
      ],
      "next_text": "1 more friend to reach ₦100",
      "rules": [
        "You get ₦100 when a friend signs up with your code and pays a bill of ₦1,000 or more.",
        "Your friend gets ₦50 at the same time.",
        "Milestone bonuses go into Earn when you reach 3, 5 and 10 friends who qualify.",
        "Each person can only be referred once."
      ]
    },
    "tasks_enabled": true,
    "tasks": [
      {
        "id": "first_transfer",
        "title": "Make your first transfer",
        "hint": "Send ₦1,000 or more to someone else this week.",
        "reward": "50.00",
        "state": "start"
      }
    ],
    "tasks_progress": "0/1",
    "week": "2026-W50",
    "tasks_reset_at": "2026-12-13T23:00:00Z"
  },
  "error": null,
  "request_id": "1b2349bcf4e74d3cbc5f22acbb50836a"
}
```

How to draw it:

| Field | Meaning | App action |
|---|---|---|
| `totals` | What is in the pot now, by header bucket, plus `total`. Strings, two decimals | Header amounts. Bonus money (task rewards and milestone bonuses) is in `bonus` |
| `can_move` | `total > 0` | Enable **Move to balance** only when true |
| `cashback_enabled` | `CASHBACK_ENABLED` for this environment | When false, `cashback_lines` is `[]`: hide the cashback card |
| `cashback_lines[]` | One line per cashback group, generated from the live cashback rules, then one closing line (`service: "all"`) | Render each `text` as is, in order. Never build or hardcode a rate in the app |
| `referral` | The referral card (below) | |
| `tasks_enabled` | `TASKS_ENABLED` for this environment | When false, `tasks` is `[]` and milestone bonuses are not shown: hide the tasks card |
| `tasks[]`, `tasks_progress` | This week's tasks, and `"claimed/listed"` as a string, e.g. `"0/1"` | Progress label |
| `week`, `tasks_reset_at` | ISO week of the Lagos week, and when it ends (Monday 00:00 Lagos, as UTC with `Z`) | "Resets Monday"; refresh after this instant |

**Deliberate gap from the design handoff (flag to design):** the handoff's Earn tab shows fixed cashback rates as promises. The backend sends **"up to"** lines instead, because each bill's cashback is also capped at half of what our provider pays us on that bill (C2), so a fixed rate would sometimes be a promise the engine does not keep. The lines are generated from the same rules the engine pays from, so the screen can never promise more than is paid. Use `cashback_lines[].text` verbatim; do not copy rate text from the handoff. Card cashback is off and has no line.

**Field traps:**
- `totals.referral` is `"0.00"` (decided 2026-12-10, D3 in the C4 SOP). The reward for each friend still goes **straight to the balance** through the existing referral flow (a `reward` history row with `meta.referral_id`), not into the pot. The lifetime total of those rewards is `referral.earned_total`. Do not add the two together.
- `tasks[].locked_text` is **present only when `state` is `"locked"`**, and absent otherwise (not `null`).
- `referral.milestones[0]` (`count: 1`, `bonus: false`) is the per friend reward paid to the balance. The others (`bonus: true`) are milestone bonuses paid into the pot. Every item has the same keys.
- `referral.invited` counts everyone who signed up with the code (except voided referrals). `joined` counts only friends who qualified and were paid for **since the Earn launch date** (backend setting `EARN_MILESTONES_FROM`), so friends from before the launch earn no milestone bonus. `joined` drives the milestones.

### The referral card

After three friends qualified and the milestone step ran (`captures/20-earn-view-after-milestone.json`, `data.referral`, verbatim; the friends were seeded referral rows, so `earned_total` is `"0.00"`):
```json
{
  "enabled": true,
  "code": "4GGPKK",
  "invited": 3,
  "joined": 3,
  "per_friend": "100.00",
  "friend_gets": "50.00",
  "earned_total": "0.00",
  "milestones": [
    {
      "count": 1,
      "reward": "100.00",
      "reached": true,
      "bonus": false,
      "paid": true
    },
    {
      "count": 3,
      "reward": "3000.00",
      "reached": true,
      "bonus": true,
      "paid": true
    },
    {
      "count": 5,
      "reward": "5000.00",
      "reached": false,
      "bonus": true,
      "paid": false
    },
    {
      "count": 10,
      "reward": "15000.00",
      "reached": false,
      "bonus": true,
      "paid": false
    }
  ],
  "next_text": "2 more friends to reach ₦5,000",
  "rules": [
    "You get ₦100 when a friend signs up with your code and pays a bill of ₦1,000 or more.",
    "Your friend gets ₦50 at the same time.",
    "Milestone bonuses go into Earn when you reach 3, 5 and 10 friends who qualify.",
    "Each person can only be referred once."
  ]
}
```
and in the same response the 3 friend bonus is in the pot:
```json
"totals": {
  "cashback": "0.00",
  "referral": "0.00",
  "bonus": "3050.00",
  "total": "3050.00"
}
```

- `code`: the user's referral code for the share sheet.
- `milestones[]`: the strip. `reached` is true once `joined >= count`; `paid` is true once the bonus is in the pot.
- `next_text` and `rules[]`: render verbatim. They are generated from the live settings, so they always match what is paid.

**UX the app must surface:** milestone bonuses are added by the hourly Earn sweep, so a milestone can show `reached: true, paid: false` for up to an hour. Show it as "on its way", not as missing. Under the transfer rule (below) the friend's reward arrives about a day after their transfer; do not show it as failed in the meantime.

**Which action qualifies a friend** is a backend setting (`REFERRAL_TRIGGER`, decided 2026-12-10 as D1; default `bill`), and `rules[0]` always states the active rule. There are no milestone bonuses by default (changed 2026-12-14, see the rewards guide):
- `bill` (default, today's rule): the friend's first bill of ₦1,000 or more. Paid at once.
- `transfer` (the handoff's rule): the friend's first transfer of ₦5,000 or more, within 30 days of signing up, **to someone other than themselves and other than the referrer** (money passed back to the referrer does not count). The friend needs a verified BVN. A transfer counts once it has stood 24 hours without being reversed, and the hourly sweep then pays, so the reward arrives about a day after the transfer; `rules[]` says so.
- `both`: whichever comes first.

### Weekly tasks

Each task can be claimed once per Lagos week. Only tasks whose feature exists are listed: today that is **Make your first transfer** (₦50). The handoff's Night Shield and savings pocket tasks are not listed until those features ship, so lay the card out for a variable number of tasks.

| `state` | Meaning | App action |
|---|---|---|
| `start` | Not done this week | Button "Start": open Send money |
| `claim` | Done this week, not claimed | Button "Claim ₦50" (amount from `reward`): `POST .../claim` |
| `claimed` | Reward is in the pot this week | Done tick, no button |
| `locked` | Done, but the account cannot earn task rewards yet | Show `locked_text`, no button |

"Make your first transfer" counts a successful transfer this week of at least ₦1,000 (backend setting) **to someone else**: another Timpbills user, or a bank account whose name is not the user's own. Sending money to the user's own bank account does not count, so the task stays on `start`. Each task carries `hint`, generated with the live minimum: show it under the title rather than writing your own.

A done task on an account with no verified BVN, or opened less than 24 hours ago (`captures/21-earn-view-task-locked.json`, `data.tasks`, verbatim):
```json
[
  {
    "id": "first_transfer",
    "title": "Make your first transfer",
    "hint": "Send ₦1,000 or more to someone else this week.",
    "reward": "50.00",
    "state": "locked",
    "locked_text": "Verify your BVN to earn task rewards."
  }
]
```

### `POST /earn/tasks/{task_id}/claim`

`POST /api/v1/earn/tasks/first_transfer/claim`. Auth: bearer token (full auth gates). No body, **no `Idempotency-Key`**: a claim can only succeed once per task per week (the database enforces it), so a retry after a lost response returns `EARN_TASK_ALREADY_CLAIMED`; treat that as done and refresh `GET /earn`. Rate limit 20 a minute.

Success, 200 (`captures/16-claim-success.json`, verbatim):
```json
{
  "success": true,
  "data": {
    "task_id": "first_transfer",
    "reward": "50.00",
    "state": "claimed",
    "week": "2026-W50",
    "totals": {
      "cashback": "0.00",
      "referral": "0.00",
      "bonus": "50.00",
      "total": "50.00"
    }
  },
  "error": null,
  "request_id": "a958733e5a44416b8dfaccac33a41750"
}
```
`totals` is the pot after the claim, so the header can update without waiting for `GET /earn`.

| Status | `error.code` | `error.message` | When | App action |
|---|---|---|---|---|
| 422 | `EARN_TASK_NOT_DONE` | `Complete this task first.` | the task is not done this week (`14`) | refresh; the state should be `start` |
| 422 | `EARN_TASK_NOT_ELIGIBLE` | `Verify your BVN to earn task rewards.` | no verified BVN (`22`) | show the message; offer BVN verification |
| 422 | `EARN_TASK_NOT_ELIGIBLE` | `Task rewards start 24 hours after you open your account.` | account under 24 hours old | show the message. **Not captured live**; string from `app/services/earn_program.py`, covered by tests |
| 409 | `EARN_TASK_ALREADY_CLAIMED` | `You have claimed this task this week.` | already claimed this week, including a retried claim (`17`) | treat as done; refresh |
| 404 | `EARN_TASK_NOT_FOUND` | `This task is not available.` | unknown task, or a task whose feature is not live (`18`) | bug or stale screen: refresh |
| 409 | `EARN_TASKS_OFF` | `Weekly tasks are not available right now.` | tasks are switched off for this environment | hide the tasks card. **Not captured live** (the capture run had tasks on); string from the service, covered by an API test |

Captures that were not live API calls, each with a `note` in the file:
- `19-milestone-bonus-in-process.json`: the milestone step of the sweep, run twice in process (one bonus, then none).
- The customer's verified BVN and account age were set in the DB, and the transfer that completes the task was written in process as a successful `bank_transfer` row (outbound transfers need the Anchor sandbox). Every `GET /earn` and claim call is a live API answer.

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
| `GET /earn`: totals, cashback lines, referral card, tasks | Yes, local app | `13`, `15`, `20`, `21` |
| Cashback lines from the seeded rules | Yes, local app | `13`; also pinned by a test against the migration seed |
| `GET /earn` with the flags off | No | The run had both flags on; shape from `tests/api/test_earn_view.py` (`cashback_lines: []`, `tasks: []`) |
| Task claim: success, already claimed, not done, unknown, not eligible (BVN) | Yes, local app | `14`, `16` to `18`, `22` |
| `EARN_TASKS_OFF`, the 24 hour lock message | No | Strings from the service; covered by tests |
| Task done by a real outbound transfer | Partly | The transfer row was written in process; the claim on it is live |
| Milestone bonus | Partly | Sweep step ran in process (`19`); its effect on `GET /earn` is live (`20`) |
| Referral credited on the friend's transfer (`REFERRAL_TRIGGER=transfer`) | No | Runs in the hourly sweep through the existing referral credit; covered by tests. Staging capture pending |
| Abuse rules: money sent back to the referrer, friend without BVN, unsettled transfer, task minimum, milestones before the launch date | No (backend only) | Covered by `tests/services/test_earn_program.py`; nothing for the app to call |
