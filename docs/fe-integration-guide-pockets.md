# FE integration guide: Savings pockets

> Backend tasks P2 (#151), P3 (#154), P4 (#157, History), P5 (admin read) and the **free lock** (section "Free lock and target date"). Every body below is copied from a real response captured against the running app (local, fake providers): `docs/fe-integration-captures/pockets-local/captures/NN-name.json`, written by `capture_pockets.py` in the same folder. IDs, references and timestamps are from that run. Tokens are shown as `<access-token>` and `<pin-token>` placeholders. The free lock captures are in `docs/fe-integration-captures/pockets-lock-local/captures/NN-name.json` (script `capture_pocket_lock.py`, same folder); the older captures were re-run on the same code, so every pocket object below now carries the two new keys. The same lock journey was then run against **staging** (Anchor sandbox, backend `0cad1f7`, `POCKETS_ENABLED` on) and is in `docs/fe-integration-captures/pockets-lock-staging/captures/NN-name.json` (script `capture_pocket_lock_staging.py`): real HTTP only, no database edits, so the two steps that need time (the 48 hour break finishing and the lock day arriving) are NOT in the staging set. The staging bodies match the local ones in shape and in every error string. The flag off answers and those two clock steps exist only in the local set. The app's test fixtures (`test/fixtures/pockets/lock-*.json`) are copied from the staging captures.

## What the feature is

A **pocket** is money the customer sets aside for a goal ("Rent", "New phone"). It never leaves their account and **earns nothing**: never show or imply interest. Money moves in two ways:

- **Add money**: balance → pocket. Needs the PIN.
- **Move back**: pocket → balance. No PIN, and it works even when pockets are switched off. The one exception is a pocket the customer **locked on purpose** (free lock, below): the server then refuses with 409 `POCKET_LOCKED` until the lock day or until a 48 hour break has run.

Deleting a pocket moves whatever is in it back to the balance in the same step (refused with 409 `POCKET_LOCKED` while a locked pocket holds money).

What changes on Home: the account still holds the same money, but pocket money is no longer spendable. Show `available_balance` as the spendable figure and `pockets_total` as "Saved". See the traps below before using `balance` anywhere.

## Auth, headers, envelope

All routes need the normal access token (`Authorization: Bearer <access-token>`).

| Route | `Idempotency-Key` | `X-Pin-Token` | App version gate (426) |
|---|---|---|---|
| `GET /api/v1/pockets` | | | |
| `GET /api/v1/pockets/{id}` | | | |
| `POST /api/v1/pockets` (create) | required | | yes |
| `PATCH /api/v1/pockets/{id}` (edit) | | | |
| `POST /api/v1/pockets/{id}/deposits` (add money) | required | **required** | yes |
| `POST /api/v1/pockets/{id}/withdrawals` (move back) | required | | yes |
| `DELETE /api/v1/pockets/{id}` | | | yes |

- **PIN:** get a token from `POST /api/v1/auth/pin/verify` (scope money ops, as for sends), then send it as the `X-Pin-Token` header. Never put the PIN in the body.
- **Idempotency-Key:** a new UUID per user action. Reuse the same key when retrying the same action after a timeout; the backend then returns the first result (see replay below).
- **Envelope:** success is `{"success": true, "data": {...}, "error": null, "request_id": "..."}`. Errors are `{"success": false, "data": null, "error": {"code", "message", "details"}, "request_id"}`. Show `error.message` and branch on `error.code`.
- **Amounts:** send strings like `"5000"` or `"1500.50"`, with at most 2 decimals. JSON numbers are accepted too, but strings avoid float surprises. Every amount comes back as a 2 decimal string.

## Home: `GET /api/v1/wallet` (new fields)

Captured before any pocket existed (`01-wallet-before.json`), then after ₦5,000 went into a pocket (`14-wallet-after-deposit.json`):

```json
{
  "balance": "50000.00", "balance_cap": "500000.00", "currency": "NGN", "provider": "anchor",
  "card_funding_enabled": false, "frozen_until_bvn": false, "bank_transfers_enabled": false,
  "spend_locked": false, "spend_locked_reason": null,
  "available_balance": "45000.00", "amount_on_hold": "0.00",
  "pockets_total": "5000.00", "pockets_enabled": true
}
```

- `pockets_total`: everything set aside, across all pockets. Show it as "Saved".
- `pockets_enabled`: show the Pockets entry point only when this is `true`. It is `false` for Paystack (legacy) wallets and while the feature is off, even if the user still has pockets (see "Flag off").

## List: `GET /api/v1/pockets`

Empty state (`02-list-empty.json`):

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "total_saved": "0.00",
    "available_balance": "50000.00",
    "pocket_count": 0,
    "max_pockets": 10,
    "can_create": true,
    "min_deposit": "100.00",
    "min_target": "1000.00",
    "lock_rules": {
      "min_days": 7,
      "max_months": 24,
      "cooling_hours": 48
    },
    "pockets": []
  },
  "error": null,
  "request_id": "30b0b9e16a78434ba513a6517af31766"
}
```

- `min_deposit`, `min_target` and `max_pockets` are live settings: use them for form hints and validation, and never hardcode 100, 1,000 or 10.
- `lock_rules` (new) is the free lock's bounds: a lock day is at least `min_days` and at most `max_months` from today, and a break takes `cooling_hours`. Use it for the date picker's range and the notice text; never hardcode 7, 24 or 48.
- `can_create` is false at the limit (`34-list-at-limit.json`: `pocket_count` 10, `max_pockets` 10) and whenever `enabled` is false. Hide or disable "New pocket" then.
- Pockets come oldest first. Only open pockets are listed.

One pocket object, as it appears in every response (`19-list-two.json`, second item):

```json
{
  "id": "7987c68f-b6b0-4de0-b04c-af6b717ec5f9",
  "name": "New phone",
  "colour": "pink",
  "colour_hex": "#C11574",
  "balance": "3500.00",
  "target_amount": "3000.00",
  "progress_percent": 100,
  "left_to_save": "0.00",
  "goal_reached": true,
  "goal_reached_at": "2026-12-10T09:32:09.137369+00:00",
  "status": "open",
  "target_date": null,
  "lock": {
    "state": "none",
    "until": null,
    "break_requested_at": null,
    "break_ready_at": null
  },
  "created_at": "2026-12-10T09:32:09.106943+00:00"
}
```

(`target_date` and `lock` are new. Both are **always present**: `target_date` is `null` when unset, and `lock` is always an object. See "Free lock and target date".)

- `colour` is one of `violet, green, amber, pink, ink`. Paint `colour_hex` (`#5B3FE6, #067647, #B54708, #C11574, #1D2939`).
- `progress_percent` is a whole number, rounded down and capped at 100 (3,499.50 of 100,000 shows 3).
- `left_to_save` is never below 0.

## Create: `POST /api/v1/pockets` → 201

Request (`03-create.json`): `{"name": "Rent", "target_amount": "100000", "colour": "green"}`

```json
{
  "success": true,
  "data": {
    "pocket": {
      "id": "8331f66d-99da-430a-82d2-dc76f7dad560",
      "name": "Rent",
      "colour": "green",
      "colour_hex": "#067647",
      "balance": "0.00",
      "target_amount": "100000.00",
      "progress_percent": 0,
      "left_to_save": "100000.00",
      "goal_reached": false,
      "goal_reached_at": null,
      "status": "open",
      "target_date": null,
      "lock": {
        "state": "none",
        "until": null,
        "break_requested_at": null,
        "break_ready_at": null
      },
      "created_at": "2026-12-15T08:51:13.459217+00:00"
    }
  },
  "error": null,
  "request_id": "afb9f018ddae4640b124efacdefc9973"
}
```

The body may also carry `target_date` and `lock_until` (both optional, `YYYY-MM-DD`): see "Free lock and target date".

Rules: the name is 2 to 30 characters after trimming (spaces are collapsed). The target is at least `min_target` and at most ₦100,000,000. A new pocket starts empty.

## Edit: `PATCH /api/v1/pockets/{id}` → 200

Send only what changed. Request (`15-patch.json`): `{"name": "House rent", "colour": "violet"}`. The answer is `{"pocket": {...}}` with the new values. The same name, target and colour rules apply (`16-patch-target-too-low-400.json`).

## Add money: `POST /api/v1/pockets/{id}/deposits` → 201

Request (`09-deposit.json`): `{"amount": "5000"}`, with `X-Pin-Token` and `Idempotency-Key`.

```json
{
  "success": true,
  "data": {
    "pocket": {
      "id": "fdff4475-45de-4754-97f9-3570c9392a9a",
      "name": "Rent",
      "colour": "green",
      "colour_hex": "#067647",
      "balance": "5000.00",
      "target_amount": "100000.00",
      "progress_percent": 5,
      "left_to_save": "95000.00",
      "goal_reached": false,
      "goal_reached_at": null,
      "status": "open",
      "created_at": "2026-12-10T09:32:08.789572+00:00"
    },
    "moved": "5000.00",
    "available_balance": "45000.00",
    "transaction": {
      "reference": "202612101032TMPKec3fc3QE09NFJK77",
      "type": "pocket_deposit",
      "status": "success",
      "amount": "5000.00",
      "created_at": "2026-12-10T09:32:08.912587+00:00"
    }
  },
  "error": null,
  "request_id": "a62d74052e39474f82d4836a4f5809fd"
}
```

- The move is instant: `transaction.status` is always `success`, so there is nothing to poll.
- Use `data.available_balance` to update Home at once, without refetching the wallet.
- The most the customer can add is the `available_balance` shown to them (`13-deposit-above-available-402.json`: ₦45,000.01 with ₦45,000 available gives 402).
- **Replay:** the same `Idempotency-Key` with the same amount returns the first result again, with the same reference (`10-deposit-replay-same-key.json`). Nothing moves twice. The same key with another amount gives 409 `POCKET_KEY_REUSED` (`11-deposit-same-key-other-amount-409.json`).
- **Goal reached:** the deposit that reaches the target sets `goal_reached: true` and `goal_reached_at` (`18-deposit-reaches-goal.json`: ₦3,500 into a ₦3,000 pocket, so going over the target is allowed). Celebrate once, when `goal_reached` turns true in a deposit answer.

## Move back: `POST /api/v1/pockets/{id}/withdrawals` → 201

- Part: `{"amount": "1500.50"}` (`20-withdraw-part.json`).
- Everything: send no body, or `{}` (`22-withdraw-all.json` sent no body).

The answer has the same shape as a deposit, with `transaction.type` `pocket_withdrawal`:

```json
"moved": "1500.50", "available_balance": "43000.50",
"transaction": {"reference": "202612101032TMPKec3fc3HAG6DBYZRF", "type": "pocket_withdrawal", "status": "success", "amount": "1500.50", ...}
```

(Trimmed from `20-withdraw-part.json`; the `pocket` object is as above, with `balance` `3499.50`.) There is no PIN, because the money stays with the customer. This works while the account is restricted, under a hold, and with the feature off.

## Detail: `GET /api/v1/pockets/{id}` → 200

`24-detail.json`, after one deposit and two moves back. The newest 20 entries come first:

```json
{
  "success": true,
  "data": {
    "pocket": { "id": "fdff4475-45de-4754-97f9-3570c9392a9a", "name": "House rent", "colour": "violet", "colour_hex": "#5B3FE6", "balance": "0.00", "target_amount": "100000.00", "progress_percent": 0, "left_to_save": "100000.00", "goal_reached": false, "goal_reached_at": null, "status": "open", "created_at": "2026-12-10T09:32:08.789572+00:00" },
    "available_balance": "46500.00",
    "entries": [
      { "id": "2bc62401-0b5f-4050-b059-3d15df2d2e1c", "kind": "withdrawal", "amount": "3499.50", "pocket_balance_after": "0.00", "reference": "202612101032TMPKec3fc33SDF7HAX6K", "created_at": "2026-12-10T09:32:09.219837+00:00" },
      { "id": "efcd0087-0025-465d-80a3-a1a2162c6996", "kind": "withdrawal", "amount": "1500.50", "pocket_balance_after": "3499.50", "reference": "202612101032TMPKec3fc3HAG6DBYZRF", "created_at": "2026-12-10T09:32:09.186583+00:00" },
      { "id": "baa06fd0-a36e-4bd3-b1f3-e7705d4b2ffb", "kind": "deposit", "amount": "5000.00", "pocket_balance_after": "5000.00", "reference": "202612101032TMPKec3fc3QE09NFJK77", "created_at": "2026-12-10T09:32:08.935526+00:00" }
    ]
  },
  "error": null,
  "request_id": "721aa0ed372f4bc49f33130fb30ae1e4"
}
```

`kind` is one of:

| `kind` | Suggested line |
|---|---|
| `deposit` | "Added" |
| `withdrawal` | "Moved to balance" |
| `close` | "Moved to balance" (when the pocket was deleted) |
| `shortfall` | "Moved to balance" (see the shortfall section) |

Amounts are always positive; the kind gives the direction. An entry's `reference` matches the transaction reference in the move answer and in History.

## Delete: `DELETE /api/v1/pockets/{id}` → 200

`29-delete-with-money.json` (the pocket held ₦2,500):

```json
{
  "success": true,
  "data": {
    "moved_to_balance": "2500.00",
    "available_balance": "3000.00",
    "pocket": { "id": "fdff4475-45de-4754-97f9-3570c9392a9a", "name": "House rent", "colour": "violet", "colour_hex": "#5B3FE6", "balance": "0.00", "target_amount": "100000.00", "progress_percent": 0, "left_to_save": "100000.00", "goal_reached": false, "goal_reached_at": null, "status": "closed", "created_at": "2026-12-10T09:32:08.789572+00:00" },
    "transaction": { "reference": "202612101032TMPKec3fc3ZJE1656Y86", "type": "pocket_withdrawal", "status": "success", "amount": "2500.00", "created_at": "2026-12-10T09:32:09.444895+00:00" }
  },
  "error": null,
  "request_id": "ddd1ad13023c40c7966b5cb711c47819"
}
```

- Before deleting, confirm with the user and say how much goes back. Suggested copy: "₦2,500 will move back to your balance."
- **Not captured live:** deleting an empty pocket. `tests/api/test_pockets.py` (`test_delete_empty_pocket_has_no_transaction`) asserts the answer has `moved_to_balance` `"0.00"` and `transaction` `null`.
- A deleted pocket is gone: `GET /pockets/{id}` then answers 409 `POCKET_CLOSED` (`30-detail-deleted-409.json`). Go back to the list.

## Free lock and target date

**What it is, in the customer's terms.** A pocket can have a **target date** ("I want this by June"), which is only a label and a countdown. Separately, a customer can choose to **lock** a pocket until a date. The lock is a promise they make to themselves: while it holds, the server will not move the money back to the balance or delete the pocket. **It costs nothing**: no fee, no penalty, no share of the saved money, and nothing is earned. The money is theirs the whole time. Adding more money is always allowed. Breaking a lock is free but takes **48 hours** (they can cancel any time before). After the lock day the pocket unlocks by itself.

**Terms line for the lock screen** (approved wording, no dashes, no interest words): "Your money stays yours. You choose the date. Breaking the lock takes 48 hours. There is no charge."

**Every route here needs only the normal access token. No PIN, no idempotency key.**

Capture names: `lock NN` is `pockets-lock-local/captures/NN-*.json`, `gaps NN` is `pockets-gaps-local/captures/NN-*.json` (pocket gaps, 2026-12-15).

### Rules to read from the list (nothing hardcoded)

`GET /pockets` carries, besides `lock_rules` (`min_days` 7, `max_months` 24, `cooling_hours` 48), two new keys (`gaps/19`):

```json
"lock_rules": { "min_days": 7, "max_months": 24, "cooling_hours": 48, "break_cooldown_hours": 24 },
"target_date_rules": { "min_days": 1, "max_years": 10 }
```

Use `target_date_rules` for the target date picker: the earliest day is today plus `min_days`, the latest is today plus `max_years` years (Nigeria time). Editing or clearing the target date never changes the lock.

### The `lock` object (on every pocket, always present)

```json
{
  "id": "e80eeca0-9942-40fe-91a3-ef535b15776f",
  "name": "Rent",
  "balance": "30000.00",
  "target_date": "2027-04-14",
  "lock": {
    "state": "breaking",
    "until": "2027-02-13",
    "break_requested_at": "2026-12-15T08:50:58.916274+00:00",
    "break_ready_at": "2026-12-17T08:50:58.916274+00:00",
    "break_available_at": null
  }
}
```

(Trimmed from `lock/13-break-lock.json`, a pocket being broken. **`break_available_at` is new** (pocket gaps, 2026-12-15) and is on every pocket; the `lock/` captures from the first release do not have it, the `gaps/` captures do.)

| `lock.state` | Meaning | `until` | `break_requested_at`, `break_ready_at` | What the app shows |
|---|---|---|---|---|
| `none` | No lock, the lock day has passed, or a break has finished | `null` | `null`, `null` | Normal pocket. Offer "Lock this pocket" |
| `locked` | Money cannot move back or be deleted | the lock day | `null`, `null` | Lock badge, "Locked until {until}", a "Break lock" action |
| `breaking` | Still locked; a break is cooling down | the lock day | both set (UTC, ISO) | "Ready on {break_ready_at, shown in the phone's time}", a "Cancel break" action |

- **`break_available_at`** is `null` unless a break was cancelled in the last 24 hours and the pocket is `locked`. Then it is the first moment a new break may be asked (`gaps/05`, `"2026-12-16T11:43:36.140998+00:00"`). Show "You can break this lock again on {date and time}" and disable "Break lock" until then. See "Cancel the break".
- `until` and `target_date` are **calendar days** (`YYYY-MM-DD`, Nigeria time). Show them as dates, never as times. `break_*` are timestamps with offset.
- **`until` and `break_*` are `null` whenever `state` is `none`**, even if the pocket was locked before. Do not remember an old date.
- The lock day itself is open: money can be moved back **on** the day `until` (from 00:00 Nigeria time).
- `break_ready_at` is the earlier of 48 hours after the request and the start of the lock day.
- A pocket with a finished break is `none` and stays unlocked until the customer locks it again.
- **When `enabled` is `false` (pockets off) ignore `lock`**: the lock is not enforced then, so do not show a lock the server will not apply.
- The server decides. The app may count down, but must not hide a button just because its own clock thinks the lock is over: ask the server (refresh the pocket) when the countdown reaches zero.

### Create with a target date and a lock

Request (`lock/02-create-locked-with-target-date.json`): `{"name": "Rent", "target_amount": "100000", "colour": "green", "target_date": "2027-04-14", "lock_until": "2027-02-13"}`. Both new fields are optional.

```json
{
  "id": "e80eeca0-9942-40fe-91a3-ef535b15776f",
  "name": "Rent",
  "balance": "0.00",
  "target_date": "2027-04-14",
  "lock": {
    "state": "locked",
    "until": "2027-02-13",
    "break_requested_at": null,
    "break_ready_at": null
  }
}
```

(Trimmed; the full pocket object is as above. Status 201.)

- `lock_until`: a day between `lock_rules.min_days` and `lock_rules.max_months` from today. Otherwise 400 `POCKET_LOCK_TOO_SOON` / `POCKET_LOCK_TOO_FAR` / `POCKET_LOCK_DATE_INVALID`. A bad lock date creates **nothing** (no half made pocket).
- `target_date`: tomorrow or later, within 10 years, else 400 `POCKET_TARGET_DATE_INVALID` (`lock/06`).
- The idempotency check covers both fields: the same key with a different lock is 409 `IDEMPOTENCY_CONFLICT` (tested, not captured).

### Lock an existing pocket: `POST /api/v1/pockets/{id}/lock` → 200

Request `{"until": "2027-01-14"}` (`lock/25-lock-existing-pocket.json`); the answer is `{"pocket": {...}}`.

- Only a pocket whose `lock.state` is `none` can be locked. Any other date on a pocket that is locked or being broken is 409 `POCKET_ALREADY_LOCKED` (`lock/27`). **Asking again for the lock it already has is a safe 200** (`lock/26`), so a retry after a lost reply works.
- A pocket can be locked again after its lock day passed (`lock/33`) or after a break finished.
- 403 `FEATURE_DISABLED` while pockets are off (`lock/41`).
- Errors: 400 `POCKET_LOCK_DATE_INVALID` (`lock/28`, and a missing `until` `lock/29`), 400 `POCKET_LOCK_TOO_SOON` (`lock/30`).

### Money while locked

- **Deposit** works as usual and answers with the pocket (`lock/07`).
- **Move back** and **Delete** are refused (409 `POCKET_LOCKED` with the lock day inside `message`, `lock/08` to `lock/10`):

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "POCKET_LOCKED",
    "message": "This pocket is locked until 13 February 2027. The money is still yours. To use it sooner, break the lock and it will be ready 48 hours later, at no charge.",
    "details": null
  },
  "request_id": "8260fbee941145a8bcbae0df93f29e72"
}
```

- While a break is running they are refused with 409 `POCKET_LOCK_BREAKING` (`lock/15`, `lock/16`):

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "POCKET_LOCK_BREAKING",
    "message": "You are breaking this lock. The money will be ready on 17 December 2026 at 9:50 am. You can cancel the break until then.",
    "details": null
  },
  "request_id": "956d5420afdf45f98048fed5fc274ea1"
}
```

- **An empty locked pocket can be deleted**, and moving back from an empty pocket still answers `POCKET_EMPTY`. The lock guards money, not the pocket itself.
- When the server refuses with either code, **refresh the pocket** (`GET /pockets/{id}`) and show its `lock`; the app's idea of the state may be stale.
- **Shortfall moves are not blocked** (see "Shortfall"). They are not the customer withdrawing.

### Break the lock: `POST /api/v1/pockets/{id}/lock/break` → 200

No body. The pocket comes back with `lock.state` `breaking` (`lock/13`, shown above). **Show this before the customer confirms** (UX consequence the app must surface): "Breaking the lock is free. Your money will be ready in 48 hours, on {date and time}. You can cancel any time before then and the lock stays." Then, after the call, show `break_ready_at`.

- A second break while one is running is a **200 with the very same `break_requested_at` and `break_ready_at`** (`lock/14`): repeating it cannot extend or shorten the wait. The customer also gets a push once ("Lock break started"), not twice.
- 409 `POCKET_NOT_LOCKED` when there is nothing to break (`lock/23`; also after the lock day).

### Cancel the break: `DELETE /api/v1/pockets/{id}/lock/break` → 200

No body. The pocket comes back `locked` again with the break fields `null` (`lock/17`). Asking to break again later starts a **fresh 48 hours** (`lock/19`): cancelling and re-asking never saves time.

- **One break request per pocket per 24 hours (new).** After a cancel, asking again before 24 hours have passed **since the cancelled request** is 409 `POCKET_BREAK_COOLDOWN` (`gaps/06`, nothing changes, no push):

```json
{
  "success": false, "data": null,
  "error": {
    "code": "POCKET_BREAK_COOLDOWN",
    "message": "You cancelled a break on this pocket a short while ago. You can start a new one from 16 December 2026 at 12:43 pm.",
    "details": null
  }
}
```

  The same moment is `lock.break_available_at` on the pocket after the cancel (`gaps/05`), so the app can show it and disable the button without trying. Once it has passed the request is a normal 200 and the field is `null` again (`gaps/07`). Cancelling late (24 hours or more after the request) leaves no hold. The hold is per pocket and never delays the lock day or a finished break. **UX consequence to surface:** when the customer cancels a break, tell them they can ask again after 24 hours.
- 409 `POCKET_BREAK_NOT_PENDING` when no break is running (`lock/18`) **or when it already finished** (`lock/20`, the response is the same, the money can already be moved).

### After the wait, or after the lock day

Once `break_ready_at` or `until` has come, the pocket is `none` and moving back works. Captured with the clock moved (see "Verification"): detail (`lock/21`, `lock/32`) shows `state: none`, and the move back answers 201 with `lock.state` `none` and `until` `null`:

```json
{
  "id": "e80eeca0-9942-40fe-91a3-ef535b15776f",
  "name": "Rent",
  "balance": "20000.00",
  "target_date": "2027-04-14",
  "lock": {
    "state": "none",
    "until": null,
    "break_requested_at": null,
    "break_ready_at": null
  }
}
```

(Trimmed from `lock/22-withdraw-after-the-break.json`; the answer also has `moved`, `available_balance` and `transaction` as in "Move back".)

### Edit the target date: `PATCH /api/v1/pockets/{id}`

`{"target_date": "2027-04-14"}` sets it (`lock/34`), `{"target_date": null}` **clears it** (`lock/36`), and leaving it out leaves it as it is (`lock/35`, a rename). This is the only field where `null` means clear. It can change while the pocket is locked, and while pockets are off it answers 403 `FEATURE_DISABLED` like every edit. A past or distant date is 400 `POCKET_TARGET_DATE_INVALID` (`lock/37`).

### Flag off

With pockets switched off the lock is **not enforced**, so turning the feature off never strands money (`lock/42`: a pocket that was locked, moved back with the flag off). Setting a lock is 403 `FEATURE_DISABLED` (`lock/41`). Another customer's pocket is 404 `POCKET_NOT_FOUND` on all three lock routes (`lock/38`, `lock/39`).

### Push and inbox

All go to the notification inbox as well as push (`GET /notifications`), and are written to `notification_logs`.

| Event (`type` in the inbox) | When | Title | Body | Category |
|---|---|---|---|---|
| `pocket_lock_break_started` | a break starts | Lock break started | Your {name} pocket will be ready on {date and time}. There is no charge. You can cancel the break in the app until then. | security (never switched off) |
| `pocket_lock_ready` (new) | a break has finished | Your pocket is ready | The lock break on your {name} pocket is done. You can move the money back to your balance now. (`gaps/12`) | transaction alerts (the customer's preference applies) |
| `pocket_lock_ready` (new) | the lock day has arrived | Your lock has ended | The lock on your {name} pocket has ended. You can move the money back to your balance now. (`gaps/14`) | transaction alerts |
| `pocket_shortfall_lock_lifted` (new) | a forced shortfall had to use a locked pocket | Money moved from your pockets | We moved ₦25,000 from your pockets back to your balance to cover a balance correction. This included locked money in Rent, so the lock is lifted for the amount we moved. (`gaps/22`) | transaction alerts |

- **One "ready" push per lock.** A sweep runs every 15 minutes, so it arrives up to about 15 minutes after the moment (the money is movable from the moment itself: the server decides, not the push). A second sweep sends nothing (`gaps/13`). A pocket that is empty, an old moment (more than 24 hours back) and an account on hold are marked and not pushed. Locking the pocket again earns a new push.
- The app should still refresh the pocket when it opens or when a countdown ends: the push can be switched off or delayed.
- The inbox row has no `reference` or `destination`: open the Pockets list.

## Errors

Every row is captured (file in the last column; `lock NN` means `pockets-lock-local/captures/NN-*.json`) except where marked.

| Status | `code` | `message` (verbatim) | When | FE action | Capture |
|---|---|---|---|---|---|
| 400 | `POCKET_NAME_INVALID` | Give your pocket a name of 2 to 30 characters. | create, edit | inline on name | 04 |
| 400 | `POCKET_TARGET_TOO_LOW` | Your target must be at least ₦1,000. | create, edit | inline on target | 05, 16 |
| 400 | `POCKET_TARGET_TOO_HIGH` | (not captured; from the service) | target above ₦100,000,000 | inline on target | |
| 400 | `POCKET_TARGET_INVALID` | (not captured) | not a number, or more than 2 decimals | inline | |
| 400 | `POCKET_COLOUR_INVALID` | Choose one of the pocket colours. | unknown colour | should not happen with a picker | 06 |
| 400 | `POCKET_AMOUNT_TOO_LOW` | Add at least ₦100 at a time. | deposit below `min_deposit` | inline | 12 |
| 400 | `POCKET_AMOUNT_INVALID` | (not captured) | not a number, ≤ 0, or more than 2 decimals | inline | |
| 400 | `IDEMPOTENCY_KEY_REQUIRED` | Idempotency-Key header required for this endpoint | header missing | app bug | 07 |
| 401 | `PIN_TOKEN_REQUIRED` | Missing X-Pin-Token | deposit without PIN token | ask for the PIN | 08 |
| 402 | `INSUFFICIENT_BALANCE` | Your balance is not enough to add this amount. | deposit above available | show message; keep the sheet open | 13, 26 |
| 403 | `FEATURE_DISABLED` | Pockets are not available right now. | create, edit or deposit with the feature off | refresh the list (`enabled` false) | 42, 43 |
| 403 | `POCKETS_NOT_AVAILABLE` | (not captured; tested) | Paystack wallet | hide the entry point (`pockets_enabled` false) | |
| 404 | `POCKET_NOT_FOUND` | We could not find that pocket. | wrong id, or another user's pocket | back to the list | 31 |
| 400 | `POCKET_LOCK_DATE_INVALID` | Choose a lock date from the calendar. | `lock_until` or `until` missing or not `YYYY-MM-DD` | inline on the date | lock 05, 28, 29 |
| 400 | `POCKET_LOCK_TOO_SOON` | Choose a lock date at least 7 days from today. | lock day under 7 days away | inline on the date | lock 03, 30 |
| 400 | `POCKET_LOCK_TOO_FAR` | Choose a lock date within 24 months from today. | lock day more than 24 months away | inline on the date | lock 04 |
| 400 | `POCKET_TARGET_DATE_INVALID` | Choose a target date in the future, within 10 years. | target day today or earlier, over 10 years, or not a date | inline on the date | lock 06, 37 |
| 409 | `POCKET_LOCKED` | This pocket is locked until 13 February 2027. The money is still yours. To use it sooner, break the lock and it will be ready 48 hours later, at no charge. | move back or delete (with money in it) while locked | show the message; offer "Break lock" | lock 08, 09, 10 |
| 409 | `POCKET_LOCK_BREAKING` | You are breaking this lock. The money will be ready on 17 December 2026 at 9:50 am. You can cancel the break until then. | move back or delete while a break is running | show the message; offer "Cancel break" | lock 15, 16 |
| 409 | `POCKET_ALREADY_LOCKED` | This pocket is already locked. | lock a pocket that is locked (another date) or being broken | refresh the pocket | lock 27 |
| 409 | `POCKET_NOT_LOCKED` | This pocket is not locked. | break a pocket with no lock (or whose lock ended) | refresh the pocket | lock 23 |
| 409 | `POCKET_BREAK_NOT_PENDING` | There is no lock break to cancel. | cancel when no break is running (or it already finished) | refresh the pocket | lock 18, 20 |
| 409 | `POCKET_BREAK_COOLDOWN` | You cancelled a break on this pocket a short while ago. You can start a new one from 16 December 2026 at 12:43 pm. | break asked within 24 hours of a cancelled break | show the message; the pocket's `lock.break_available_at` has the same moment | gaps 06 |
| 409 | `POCKET_CLOSED` | This pocket has been deleted. | any call on a deleted pocket | back to the list | 30 |
| 409 | `POCKET_LIMIT_REACHED` | You can have up to 10 pockets. | create at the limit | show message | 33 |
| 409 | `POCKET_KEY_REUSED` | This request was already used for a different move. | same key, different move | new key, retry | 11 |
| 409 | `TX_IN_FLIGHT` | (not captured; tested) | another money move for this user is running | retry after a few seconds | |
| 422 | `POCKET_AMOUNT_ABOVE_BALANCE` | That is more than this pocket holds. | move back more than the pocket holds | inline | 21 |
| 422 | `POCKET_EMPTY` | There is no money in this pocket. | move back from an empty pocket | disable "Move back" when `balance` is 0 | 23 |
| 423 | `ACCOUNT_RESTRICTED` | (not captured; tested) | suspended or closed account | the app's existing restricted screen | |
| 426 | `APP_UPDATE_REQUIRED` | Please update Timpbills to continue. | build below the minimum | the existing update prompt | 46 |
| 503 | `SERVICE_UNAVAILABLE` | (not captured) | lock service down | retry later | |

The 402 code is the app's existing `INSUFFICIENT_BALANCE`, with pocket copy.

## Field traps

1. **`balance` is the whole account, including pocket money.** After saving ₦5,000, `GET /wallet` still says `balance` `50000.00`. Showing `balance` as spendable would offer money the customer cannot spend; every send would then fail with 402. Spendable is `available_balance`.
2. **Three different "available" values can be on screen.** They all mean the same thing: what the customer can spend now. Use the newest one you have: a move answer's `data.available_balance`, then the list's or detail's, then `GET /wallet`'s.
3. **`moved` vs `moved_to_balance`.** Deposit and move back say `moved`; delete says `moved_to_balance`.
4. **`transaction` can be `null`** on delete (empty pocket). It is never null on a deposit or move back.
5. **`goal_reached` means "reached at least once", not "at target now".** After the money moves back, `balance` is `0.00` and `progress_percent` is 0, but `goal_reached` stays `true` (`44-flag-off-withdraw.json`). Use `progress_percent` for the bar and `goal_reached` only for a badge, if at all.
6. **`goal_reached_at` is `null` until reached.** It is present but null, never absent.
7. **`amount_on_hold` only counts holds the customer was told about.** Compliance can place a hold the customer is never told about. It never appears in `amount_on_hold` or in any `available_balance` the app gets (`38-silent-hold-wallet.json`: a ₦15,000 silent hold, `available_balance` still `20000.00`). This is deliberate. Never compute `balance - amount_on_hold - pockets_total` yourself; show the backend's `available_balance`.

## Holds

A hold the customer was told about lowers `available_balance`, and pockets cannot take that money (`25-wallet-with-hold.json`: balance ₦50,000, on hold ₦44,000, saved ₦3,500, available ₦2,500). Adding ₦3,000 then gives 402 (`26`); adding ₦2,500 works (`27`). Moving money back always works under a hold (`28`).

## Shortfall (rare; cannot be triggered from the app)

If a debit the backend cannot refuse (money Anchor already moved) lowers the account below what is saved, the backend moves the gap back out of the pockets. **Order (changed 2026-12-15): unlocked pockets first (newest first), then a pocket with a break running, then a locked pocket, so a payment never fails for lack of funds and a lock gives way only as a last resort.** When a locked pocket is used:

- the **lock stays on whatever is left** of that pocket (`lock` unchanged, `gaps/20`); only the amount taken is out of the lock. A pocket drained to zero keeps its lock date, so a later deposit is locked again;
- the History row is titled **"Moved from Rent, lock lifted"** and its `meta` says so in plain words (`gaps/21`): `"note": "Moved from your locked Rent pocket to cover a balance correction. The lock is lifted for this amount."`, `"lock_lifted": true`;
- the customer gets one push in place of the plain one (`pocket_shortfall_lock_lifted` above, `gaps/22`); a shortfall that stays inside unlocked pockets sends the plain "We moved ₦9,000 ..." push and the row is titled "Moved from Trip".

The FE shows the History `label` as it is. **Captured live except the trigger**: the forced debit was a script call to the wallet service (the app cannot cause one); everything after it is a real API answer (`gaps/18` to `gaps/22`). With the flag off locks are not in the way and the old order (newest first) applies.

## Deleting the account with money in a locked pocket

`DELETE /api/v1/users/me` and the public `POST /api/v1/account/deletion-request` already refused a non empty balance (409 `WALLET_NOT_EMPTY`: "Withdraw your wallet balance before deleting your account."). **New:** when part of that balance is in a pocket whose lock is in force, the code is 409 **`POCKET_LOCKED_NOT_EMPTY`** and the message names the pocket and what to do (`gaps/23`):

```json
{
  "success": false, "data": null,
  "error": {
    "code": "POCKET_LOCKED_NOT_EMPTY",
    "message": "Your Rent pocket is locked until 14 April 2027 and still holds money. Break the lock (it takes 48 hours, at no charge) or wait for the lock day, then move your money out of your account before deleting it.",
    "details": null
  }
}
```

Show the `message` as it is (the delete screen already does; an unknown 409 code must fall back to the message). Variants (from the service, tests only): a pocket whose break is running says "Your Rent pocket still holds money. Its lock break will be done on 17 December 2026 at 10:00 am. After that, move your money out of your account before deleting it."; several pockets are named together ("Your Rent and Car pockets are locked and still hold money. Break each lock ..."). A lock that has ended, or pockets switched off, gives the plain `WALLET_NOT_EMPTY`. The delete screen also carries a standing line about it (app PR).

## Flag off

With pockets switched off the lock is **not enforced**, so turning the feature off never strands money (`lock/42`: a pocket that was locked, moved back with the flag off). Setting a lock is 403 `FEATURE_DISABLED` (`lock/41`). Another customer's pocket is 404 `POCKET_NOT_FOUND` on all three lock routes (`lock/38`, `lock/39`).

### Push and inbox

All go to the notification inbox as well as push (`GET /notifications`), and are written to `notification_logs`.

| Event (`type` in the inbox) | When | Title | Body | Category |
|---|---|---|---|---|
| `pocket_lock_break_started` | a break starts | Lock break started | Your {name} pocket will be ready on {date and time}. There is no charge. You can cancel the break in the app until then. | security (never switched off) |
| `pocket_lock_ready` (new) | a break has finished | Your pocket is ready | The lock break on your {name} pocket is done. You can move the money back to your balance now. (`gaps/12`) | transaction alerts (the customer's preference applies) |
| `pocket_lock_ready` (new) | the lock day has arrived | Your lock has ended | The lock on your {name} pocket has ended. You can move the money back to your balance now. (`gaps/14`) | transaction alerts |
| `pocket_shortfall_lock_lifted` (new) | a forced shortfall had to use a locked pocket | Money moved from your pockets | We moved ₦25,000 from your pockets back to your balance to cover a balance correction. This included locked money in Rent, so the lock is lifted for the amount we moved. (`gaps/22`) | transaction alerts |

- **One "ready" push per lock.** A sweep runs every 15 minutes, so it arrives up to about 15 minutes after the moment (the money is movable from the moment itself: the server decides, not the push). A second sweep sends nothing (`gaps/13`). A pocket that is empty, an old moment (more than 24 hours back) and an account on hold are marked and not pushed. Locking the pocket again earns a new push.
- The app should still refresh the pocket when it opens or when a countdown ends: the push can be switched off or delayed.
- The inbox row has no `reference` or `destination`: open the Pockets list.

## Errors

Every row is captured (file in the last column; `lock NN` means `pockets-lock-local/captures/NN-*.json`) except where marked.

| Status | `code` | `message` (verbatim) | When | FE action | Capture |
|---|---|---|---|---|---|
| 400 | `POCKET_NAME_INVALID` | Give your pocket a name of 2 to 30 characters. | create, edit | inline on name | 04 |
| 400 | `POCKET_TARGET_TOO_LOW` | Your target must be at least ₦1,000. | create, edit | inline on target | 05, 16 |
| 400 | `POCKET_TARGET_TOO_HIGH` | (not captured; from the service) | target above ₦100,000,000 | inline on target | |
| 400 | `POCKET_TARGET_INVALID` | (not captured) | not a number, or more than 2 decimals | inline | |
| 400 | `POCKET_COLOUR_INVALID` | Choose one of the pocket colours. | unknown colour | should not happen with a picker | 06 |
| 400 | `POCKET_AMOUNT_TOO_LOW` | Add at least ₦100 at a time. | deposit below `min_deposit` | inline | 12 |
| 400 | `POCKET_AMOUNT_INVALID` | (not captured) | not a number, ≤ 0, or more than 2 decimals | inline | |
| 400 | `IDEMPOTENCY_KEY_REQUIRED` | Idempotency-Key header required for this endpoint | header missing | app bug | 07 |
| 401 | `PIN_TOKEN_REQUIRED` | Missing X-Pin-Token | deposit without PIN token | ask for the PIN | 08 |
| 402 | `INSUFFICIENT_BALANCE` | Your balance is not enough to add this amount. | deposit above available | show message; keep the sheet open | 13, 26 |
| 403 | `FEATURE_DISABLED` | Pockets are not available right now. | create, edit or deposit with the feature off | refresh the list (`enabled` false) | 42, 43 |
| 403 | `POCKETS_NOT_AVAILABLE` | (not captured; tested) | Paystack wallet | hide the entry point (`pockets_enabled` false) | |
| 404 | `POCKET_NOT_FOUND` | We could not find that pocket. | wrong id, or another user's pocket | back to the list | 31 |
| 400 | `POCKET_LOCK_DATE_INVALID` | Choose a lock date from the calendar. | `lock_until` or `until` missing or not `YYYY-MM-DD` | inline on the date | lock 05, 28, 29 |
| 400 | `POCKET_LOCK_TOO_SOON` | Choose a lock date at least 7 days from today. | lock day under 7 days away | inline on the date | lock 03, 30 |
| 400 | `POCKET_LOCK_TOO_FAR` | Choose a lock date within 24 months from today. | lock day more than 24 months away | inline on the date | lock 04 |
| 400 | `POCKET_TARGET_DATE_INVALID` | Choose a target date in the future, within 10 years. | target day today or earlier, over 10 years, or not a date | inline on the date | lock 06, 37 |
| 409 | `POCKET_LOCKED` | This pocket is locked until 13 February 2027. The money is still yours. To use it sooner, break the lock and it will be ready 48 hours later, at no charge. | move back or delete (with money in it) while locked | show the message; offer "Break lock" | lock 08, 09, 10 |
| 409 | `POCKET_LOCK_BREAKING` | You are breaking this lock. The money will be ready on 17 December 2026 at 9:50 am. You can cancel the break until then. | move back or delete while a break is running | show the message; offer "Cancel break" | lock 15, 16 |
| 409 | `POCKET_ALREADY_LOCKED` | This pocket is already locked. | lock a pocket that is locked (another date) or being broken | refresh the pocket | lock 27 |
| 409 | `POCKET_NOT_LOCKED` | This pocket is not locked. | break a pocket with no lock (or whose lock ended) | refresh the pocket | lock 23 |
| 409 | `POCKET_BREAK_NOT_PENDING` | There is no lock break to cancel. | cancel when no break is running (or it already finished) | refresh the pocket | lock 18, 20 |
| 409 | `POCKET_BREAK_COOLDOWN` | You cancelled a break on this pocket a short while ago. You can start a new one from 16 December 2026 at 12:43 pm. | break asked within 24 hours of a cancelled break | show the message; the pocket's `lock.break_available_at` has the same moment | gaps 06 |
| 409 | `POCKET_CLOSED` | This pocket has been deleted. | any call on a deleted pocket | back to the list | 30 |
| 409 | `POCKET_LIMIT_REACHED` | You can have up to 10 pockets. | create at the limit | show message | 33 |
| 409 | `POCKET_KEY_REUSED` | This request was already used for a different move. | same key, different move | new key, retry | 11 |
| 409 | `TX_IN_FLIGHT` | (not captured; tested) | another money move for this user is running | retry after a few seconds | |
| 422 | `POCKET_AMOUNT_ABOVE_BALANCE` | That is more than this pocket holds. | move back more than the pocket holds | inline | 21 |
| 422 | `POCKET_EMPTY` | There is no money in this pocket. | move back from an empty pocket | disable "Move back" when `balance` is 0 | 23 |
| 423 | `ACCOUNT_RESTRICTED` | (not captured; tested) | suspended or closed account | the app's existing restricted screen | |
| 426 | `APP_UPDATE_REQUIRED` | Please update Timpbills to continue. | build below the minimum | the existing update prompt | 46 |
| 503 | `SERVICE_UNAVAILABLE` | (not captured) | lock service down | retry later | |

The 402 code is the app's existing `INSUFFICIENT_BALANCE`, with pocket copy.

## Field traps

1. **`balance` is the whole account, including pocket money.** After saving ₦5,000, `GET /wallet` still says `balance` `50000.00`. Showing `balance` as spendable would offer money the customer cannot spend; every send would then fail with 402. Spendable is `available_balance`.
2. **Three different "available" values can be on screen.** They all mean the same thing: what the customer can spend now. Use the newest one you have: a move answer's `data.available_balance`, then the list's or detail's, then `GET /wallet`'s.
3. **`moved` vs `moved_to_balance`.** Deposit and move back say `moved`; delete says `moved_to_balance`.
4. **`transaction` can be `null`** on delete (empty pocket). It is never null on a deposit or move back.
5. **`goal_reached` means "reached at least once", not "at target now".** After the money moves back, `balance` is `0.00` and `progress_percent` is 0, but `goal_reached` stays `true` (`44-flag-off-withdraw.json`). Use `progress_percent` for the bar and `goal_reached` only for a badge, if at all.
6. **`goal_reached_at` is `null` until reached.** It is present but null, never absent.
7. **`amount_on_hold` only counts holds the customer was told about.** Compliance can place a hold the customer is never told about. It never appears in `amount_on_hold` or in any `available_balance` the app gets (`38-silent-hold-wallet.json`: a ₦15,000 silent hold, `available_balance` still `20000.00`). This is deliberate. Never compute `balance - amount_on_hold - pockets_total` yourself; show the backend's `available_balance`.

## Holds

A hold the customer was told about lowers `available_balance`, and pockets cannot take that money (`25-wallet-with-hold.json`: balance ₦50,000, on hold ₦44,000, saved ₦3,500, available ₦2,500). Adding ₦3,000 then gives 402 (`26`); adding ₦2,500 works (`27`). Moving money back always works under a hold (`28`).

## Shortfall (rare; cannot be triggered from the app)

If a debit the backend cannot refuse lowers the account below what is saved, the backend moves the gap back out of the newest pockets first. The customer gets one push ("We moved ₦X from your pockets back to your balance to cover a balance correction."), and the pocket's detail shows a `shortfall` entry.

The FE needs nothing special: show the entry as "Moved to balance". **Not captured live**: it needs an ops-side debit. The shape comes from `tests/services/test_pocket_service.py` (the shortfall tests), and the push copy comes from `app/services/notification_service.py`.

## Flag off

Pockets can be switched off for everyone (env `POCKETS_ENABLED`). Money must never be stranded, so (captured on a second server with the flag off):

- `GET /wallet`: `pockets_enabled` `false` (`45`). Hide the Home entry point, but if `pockets_total` > 0, keep a way to reach the list so the customer can move money back.
- `GET /pockets`: 200 with `enabled` `false` and `can_create` `false` (`41`). Hide "New pocket", "Add money" and edit.
- Create, edit and deposit: 403 `FEATURE_DISABLED` (`42`, `43`).
- Move back and delete still work (`44`: ₦3,000 moved back with the flag off).

## Access states

- **Restricted** customers can still add and move back (`36`, `37`). The money stays in their account.
- **Suspended** or **closed** customers get 423 `ACCOUNT_RESTRICTED` on every move (tested, not captured).

## History and statements (P4)

Each move writes a transaction of type `pocket_deposit` or `pocket_withdrawal` (reference prefix `TMPK`). `GET /api/v1/transactions` and `GET /api/v1/transactions/{reference}` now carry a **`label`** on every item. It is set for pocket rows and `null` for every other type. Captured in `captures-history/` by `capture_history.py`: a ₦10,000 funding, then a "School fees" pocket with ₦3,000 added, renamed "Fees", ₦1,000 moved back, then deleted with ₦2,000 in it.

Two items from `captures-history/01-history-list.json`:

```json
{
  "reference": "202612101042TMPKd7b3c1DK5KWHTV3P",
  "type": "pocket_withdrawal",
  "status": "success",
  "amount": "1000.00",
  "fee": "0.00",
  "currency": "NGN",
  "created_at": "2026-12-10T09:42:54.090347Z",
  "category": null,
  "label": "Moved from Fees",
  "meta": {
    "pocket_id": "fff8e141-55b6-4000-8faa-62bfdd9086d2",
    "pocket_name": "Fees",
    "pocket_colour": "amber"
  }
}
```

```json
{
  "reference": "202612101042TMPd7b3c16FR9EC78Z3",
  "type": "wallet_funding",
  "status": "success",
  "amount": "10000.00",
  "fee": "0.00",
  "currency": "NGN",
  "created_at": "2026-12-10T09:42:53.815188Z",
  "category": null,
  "label": null,
  "meta": {}
}
```

- **Show `label` as the row title when it is present.** Use `meta.pocket_colour` for the pockets icon tint. Other types keep the app's own titles.
- **The label keeps the name the pocket had at the time.** The deposit row says "Saved to School fees", while the later rows say "Moved from Fees" after the rename. The same rule applies to moving back, deleting and the shortfall.
- **Amounts are positive.** A `pocket_deposit` is money leaving the spendable balance (show it like a debit). A `pocket_withdrawal` is money coming back (show it like a credit). Neither is income or spending.
- **No actions on pocket rows.** No "Send again", "Redo" or "Report issue". The backend refuses a report on a pocket row with the existing 404 `TRANSACTION_NOT_FOUND` (tested, not captured).
- **Filter:** `?type=pocket_deposit&type=pocket_withdrawal` returns only pocket rows (`04-history-filter-pocket-types.json`: `total` 3).
- A deleted pocket's row has `meta.reason` `"pocket_deleted"` (`03-history-detail-delete.json`); a shortfall row has `"balance_correction"`. Both use the "Moved from" label. Ops flags never appear in `meta`.
- **Statements leave pocket rows out**: no money entered or left the account. `05-statement-csv-today.json` lists only the funding row: "Total credits, 10000.00", "Total debits, 0.00". The spend summary (`GET /api/v1/transactions/summary`) leaves them out too (tested, not captured).

## Admin console: `GET /api/v1/admin/users/{user_id}/pockets` (P5)

For the admin console (support, compliance, superadmin). Permission `users.view` (finance does not have it). Every read writes an admin audit row (`user.pockets_view`). Read only: admins cannot move pocket money. Optional `?entries=N` (1 to 200, default 50) caps the newest entries per pocket.

Captured in `captures-admin/` by `capture_admin.py`, with real password and TOTP admin sign in, and the customer's pockets made through the customer API (`04-compliance-reads-pockets-entries-2.json`, `?entries=2`):

```json
{
  "user_id": "ad72808b-c862-4855-bcad-c1e34d2f5177",
  "balance": "30000.00",
  "pockets_total": "6500.00",
  "open_pockets_total": "6500.00",
  "total_matches_pockets": true,
  "within_balance": true,
  "pockets": [
    {
      "id": "fd242889-1454-4b3a-9ab9-44ff7200c6b1",
      "name": "Rent",
      "colour": "green",
      "status": "open",
      "balance": "6500.00",
      "target_amount": "50000.00",
      "entries_total": "6500.00",
      "matches_entries": true,
      "goal_reached_at": null,
      "created_at": "2026-12-10T09:47:39.836231+00:00",
      "closed_at": null,
      "entries": [
        {
          "id": "f26bce16-bf52-4664-b17b-c34581bab8dd",
          "kind": "withdrawal",
          "amount": "1500.00",
          "pocket_balance_after": "6500.00",
          "reference": "202612101047TMPKad72802WKT3VW8P3",
          "created_at": "2026-12-10T09:47:39.945853+00:00"
        },
        {
          "id": "9d2fb545-df74-456f-af5e-e93e15a0e14b",
          "kind": "deposit",
          "amount": "8000.00",
          "pocket_balance_after": "8000.00",
          "reference": "202612101047TMPKad7280JH8A52EVA4",
          "created_at": "2026-12-10T09:47:39.918416+00:00"
        }
      ]
    },
    {
      "id": "f18c010b-6994-461d-b0fd-73af32c24815",
      "name": "Trip",
      "colour": "violet",
      "status": "closed",
      "balance": "0.00",
      "target_amount": "20000.00",
      "entries_total": "0.00",
      "matches_entries": true,
      "goal_reached_at": null,
      "created_at": "2026-12-10T09:47:39.856629+00:00",
      "closed_at": "2026-12-10T09:47:40.003942+00:00",
      "entries": [
        {
          "id": "360771f6-661f-403f-8ae2-ed233ab88d74",
          "kind": "close",
          "amount": "2000.00",
          "pocket_balance_after": "0.00",
          "reference": "202612101047TMPKad7280Y9AF3A2QHZ",
          "created_at": "2026-12-10T09:47:40.003220+00:00"
        },
        {
          "id": "5f6aada5-0f6d-4424-9603-f9d6a3aad25c",
          "kind": "deposit",
          "amount": "2000.00",
          "pocket_balance_after": "2000.00",
          "reference": "202612101047TMPKad7280AKSSF929JY",
          "created_at": "2026-12-10T09:47:39.975804+00:00"
        }
      ]
    }
  ]
}
```

- **All pockets, deleted ones too** (`status` `closed`, with `closed_at`), oldest first; entries newest first.
- **Ledger flags for ops:**
  - `total_matches_pockets`: `pockets_total` equals the sum of open pockets.
  - `within_balance`: `pockets_total` is not above `balance`.
  - Per pocket, `matches_entries`: `balance` equals `entries_total`, the signed sum of all its entries.
  - Show a warning when any of these is `false`. The nightly check alerts ops on the same three.
- **No spendable figure on purpose.** A spendable figure would subtract compliance holds, and support may not see holds. Show `balance` and `pockets_total` only.
- `kind` values: `deposit` (in), `withdrawal`, `close` and `shortfall` (out). `shortfall` means the backend moved pocket money back to cover a debit it could not refuse.

| Status | `code` | `message` | Capture |
|---|---|---|---|
| 403 | `ADMIN_FORBIDDEN` | Your role does not allow this action (`details.permission` `"users.view"`) | `captures-admin/02` |
| 404 | `USER_NOT_FOUND` | User not found (unknown or malformed id; not audited) | `captures-admin/03` |

## Verification

| Behaviour | Status | Evidence |
|---|---|---|
| Wallet fields `pockets_total`, `pockets_enabled`; `available_balance` subtracts pockets | verified live | 01, 14, 25, 45 |
| List empty, with pockets, at the limit | verified live | 02, 19, 34 |
| Create and its validation errors | verified live | 03 to 07 |
| Deposit with PIN; without PIN 401 | verified live | 08, 09 |
| Deposit replay with same key; same key other amount 409 | verified live | 10, 11 |
| Deposit below minimum, above available | verified live | 12, 13 |
| Goal reached on deposit, stays set after moving back | verified live | 18, 44 |
| Edit and its validation | verified live | 15, 16 |
| Move back part, all, too much, empty | verified live | 20 to 23 |
| Detail with entries | verified live | 24 |
| Notified hold limits deposits; move back under hold | verified live | 25 to 28 |
| Silent hold never shown, never measurable by a deposit | verified live | 38 to 40 |
| Delete with money; deleted pocket 409 | verified live | 29, 30 |
| Another user's pocket 404 | verified live | 31 |
| Limit of 10 | verified live | 32, 33 |
| Restricted customer moves both ways | verified live | 35 to 37 |
| Flag off: list, create 403, deposit 403, move back, wallet | verified live | 41 to 45 |
| Old build 426 | verified live | 46 |
| Delete an empty pocket (`transaction` null) | tests only | `tests/api/test_pockets.py` |
| Paystack wallet 403, suspended 423, `TX_IN_FLIGHT` 409 | tests only | `tests/api/test_pockets.py`, `tests/services/test_pocket_service.py` |
| Shortfall entry and push | tests only | `tests/services/test_pocket_service.py` |
| History `label` on list and detail; name kept as it was at the time | verified live | `captures-history/01` to `03` |
| Filter by pocket types | verified live | `captures-history/04` |
| Statement leaves pocket rows out | verified live | `captures-history/05` |
| Spend summary and report refusal leave pocket rows out | tests only | `tests/services/test_pocket_integrations.py` |
| Admin read: support and compliance 200, finance 403, unknown user 404 | verified live | `captures-admin/01` to `04` |
| Admin read writes one audit row per read, none on 404 | verified live (audit table read after the run) and tests | `tests/api/test_admin_pockets.py` |
| Admin ledger flags false on a drifted ledger | tests only | `tests/api/test_admin_pockets.py` |
| Create with `target_date` and `lock_until`; bad dates create nothing | verified live | lock 02 to 06 |
| Withdraw (part and all) and delete refused while locked, with nothing moved | verified live | lock 08 to 12 |
| Deposit into a locked pocket | verified live | lock 07 |
| Break: `breaking` with `break_ready_at` 48 hours later; second break changes nothing | verified live | lock 13, 14 |
| Refused while breaking; cancel; cancel again 409; ask again starts afresh | verified live | lock 15 to 19 |
| Cancel after the break finished 409; move back after the wait | verified live, **clock moved** by editing the stored times | lock 20 to 22 |
| Break on an unlocked pocket 409 | verified live | lock 23 |
| Lock an existing pocket; same date again 200; other date 409; bad dates 400 | verified live | lock 24 to 30 |
| Lock day passed: `state` none, lock again | verified live, **clock moved** | lock 31 to 33 |
| Target date set, cleared, left alone, invalid | verified live | lock 34 to 37 |
| Someone else's pocket 404 | verified live | lock 38, 39 |
| Flag off: lock refused 403, locked money moves back | verified live | lock 40 to 42 |
| The exact lock day and the exact 48 hour second; races (break and withdraw, double break, delete and withdraw, cancel and withdraw) | tests only | `tests/services/test_pocket_lock.py`, `tests/pg/test_pocket_lock_concurrency.py` (real Postgres) |
| Shortfall moves are not blocked by the lock | tests only | `tests/services/test_pocket_lock.py` |
| "Lock break started" push | tests only (copy and queueing), no device | `tests/services/test_pocket_lock.py` |
| Admin read shows `lock_state`, `lock_until`, `lock_break_ready_at` | tests only | `tests/api/test_admin_pockets.py` |
| Free lock on staging: create with lock and target date and its bad dates, deposit, withdraw (part and all) and delete refused, detail, list, break, second break, refused while breaking, cancel, cancel again 409, break again, lock an existing pocket, same date again, other date 409, bad dates, target date set, renamed, cleared, invalid, unknown pocket 404, delete of an empty locked pocket 200 | verified live on staging | `pockets-lock-staging/captures/01` to `34` |
| Staging: 48 hour break finishing, lock day passing, flag off | **not exercised on staging** (needs a clock move or the flag off), shapes from the local run | lock 20 to 22, 31 to 33, 40 to 42 |
| Staging: someone else's pocket 404 | not exercised on staging (one test user), shape from the local run | lock 38, 39 |
| **Pocket gaps (2026-12-15), local run, `pockets-gaps-local/captures/` (23 captures, script `capture_pocket_gaps.py`)** | | |
| Break, cancel, `break_available_at` on the pocket, break again 409 `POCKET_BREAK_COOLDOWN`, then 200 once the hold has passed | verified live; the passing of the hold was **simulated** by editing the stored time | gaps 03 to 08 |
| "Ready" push after a finished break and on the lock day, once only (inbox rows, `notification_logs` rows `sent`) | verified live end to end except: the clock was moved by editing stored times and the sweep was **run as a function call** (eager Celery, fake push client) instead of by the beat schedule | gaps 11 to 14, `notification-logs.json` |
| Shortfall: unlocked pockets first, locked pocket only as last resort, History label and note, push | verified live except the **forced debit, which was a script call** (the app cannot trigger one) | gaps 18 to 22 |
| Account deletion refused with the locked pocket named | verified live (`DELETE /users/me`) | gaps 23 |
| Public `POST /account/deletion-request` with a locked pocket | tests only (needs the customer's password) | `tests/api/test_account_deletion_endpoints.py` |
| Deletion message for a running break and for several pockets | tests only | `tests/services/test_pocket_gaps.py` |
| Delivery of the push to a device; the beat schedule firing the sweep on a worker | **not exercised** (no device, no worker in the local run) | |
| Shortfall against locks, break loop and the sweep claim under real row locks | tests on real Postgres | `tests/pg/test_pocket_gaps_concurrency.py` (7) |
| `target_date_rules` and `lock_rules.break_cooldown_hours` on the list | verified live | gaps 19 |

On staging one small locked pocket (100 naira of sandbox money, `Lock check`) is left on the test user, because a locked pocket that holds money cannot be removed before its break ends.
