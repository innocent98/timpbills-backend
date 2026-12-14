# FE integration guide: rewards (admin terms, referral text, ladder)

What changed on 2026-12-14, for two consumers: the **app** (`GET /earn`, `GET /users/me/referral`) and the **admin console** (Rewards screen). Every body below is copied from a real response of the running app (`docs/fe-integration-captures/rewards-local/`, script `capture_rewards.py`), trimmed only where marked.

Every reward amount is one of three things. Say which in the UI:

| Kind | Meaning | Where |
|---|---|---|
| per friend | paid to the balance for each friend who qualifies | `referral.per_friend` |
| total | what a user has earned once N friends qualify | `referral.milestones[].reward` |
| one off bonus | extra, paid once into Earn at N friends. **None by default** | `referral.milestones[].bonus_reward` |

## App: `GET /api/v1/earn` (changed fields)

### `referral.milestones[]` changed meaning

`reward` is now the **total** earned at that count, not the bonus. The counts 1, 3, 5 and 10 are always listed, plus any count that has a bonus. New field `bonus_reward`. `bonus: true` only where a one off bonus is set. A plain node is `paid` as soon as it is reached; a bonus node only after the hourly sweep pays it (show "on its way" until then).

With one bonus of ₦500 at 5 friends set by an admin, after 3 friends qualified (`captures/15`, `data.referral`, verbatim):

```json
{
  "enabled": true,
  "code": "ZXKDE8",
  "invited": 3,
  "joined": 3,
  "per_friend": "100.00",
  "friend_gets": "50.00",
  "earned_total": "300.00",
  "milestones": [
    {
      "count": 1,
      "reward": "100.00",
      "bonus": false,
      "bonus_reward": "0.00",
      "reached": true,
      "paid": true
    },
    {
      "count": 3,
      "reward": "300.00",
      "bonus": false,
      "bonus_reward": "0.00",
      "reached": true,
      "paid": true
    },
    {
      "count": 5,
      "reward": "1000.00",
      "bonus": true,
      "bonus_reward": "500.00",
      "reached": false,
      "paid": false
    },
    {
      "count": 10,
      "reward": "1500.00",
      "bonus": false,
      "bonus_reward": "0.00",
      "reached": false,
      "paid": false
    }
  ],
  "next_text": "2 more friends to earn another ₦700, including a ₦500 one off bonus",
  "rules": [
    "You get ₦100 for each friend who signs up with your code and pays a bill of ₦1,000 or more.",
    "Your friend gets ₦50 at the same time.",
    "One off bonus on top: ₦500 when 5 friends qualify. Bonuses go into Earn. You do not get one you had already passed when it started.",
    "Each person can only be referred once."
  ]
}
```

Show `next_text` and `rules[]` verbatim. A total on the ladder stops growing at the lifetime cap.

- `next_text` says what the next step **adds** ("earn another"), not a running total, so it stays true for people with older referrals. It is `null` when the next step adds nothing (lifetime cap reached, from the code, not captured): hide the line.
- A user who already had N qualified friends when a bonus at N was added does not get it, and their ladder does not show it. So two users can see different ladders (covered by tests, not captured).

### `cashback_lines[]` gained `services` and `rate_label`

`services` is the cashback services that line covers; `rate_label` is its headline rate. Services in one cap group can now have different rates, so there can be two lines with the same `service`. A screen about one service (the airtime page) picks the line whose `services` contains it, and shows no cashback claim when there is none. The closing line has `services: []` and `rate_label: ""`.

`captures/15`, `data.cashback_lines`, verbatim (an admin had lowered airtime to 1.5% and the shared daily cap to ₦150):

```json
[
  {
    "service": "airtime_data",
    "services": [
      "airtime"
    ],
    "rate_label": "1.5%",
    "text": "Airtime: up to 1.5% of what you pay, up to ₦150 a day together with Data."
  },
  {
    "service": "airtime_data",
    "services": [
      "data"
    ],
    "rate_label": "2%",
    "text": "Data: up to 2% of what you pay, up to ₦150 a day together with Airtime."
  },
  {
    "service": "electricity",
    "services": [
      "electricity"
    ],
    "rate_label": "₦50",
    "text": "Electricity: up to ₦50 on each token of ₦5,000 or more."
  },
  {
    "service": "cable",
    "services": [
      "cable"
    ],
    "rate_label": "1%",
    "text": "Cable TV: up to 1% on each renewal."
  },
  {
    "service": "all",
    "services": [],
    "rate_label": "",
    "text": "Paid into Earn when the payment succeeds. Removed if it is reversed or refunded."
  }
]
```

## App: `GET /api/v1/users/me/referral` gained `text`

Server written sentences. Use them instead of building rules from `config`, because the qualifying rule and amounts can change. `captures/03`, `data.text` and `data.config`, verbatim:

```json
{
  "text": {
    "banner": "You get ₦100 for each friend who signs up with your code and pays a bill of ₦1,000 or more.",
    "share": "Join me on Timpbills. Sign up with my code and pay a bill of ₦1,000 or more to get ₦50.",
    "rules": [
      "You get ₦100 for each friend who signs up with your code and pays a bill of ₦1,000 or more.",
      "Your friend gets ₦50 at the same time.",
      "Each person can only be referred once."
    ]
  },
  "config": {
    "referrer_reward_naira": 100,
    "referee_reward_naira": 50,
    "min_tx_amount_naira": 1000,
    "daily_cap": 5,
    "lifetime_cap_naira": 50000,
    "clawback_window_days": 7
  }
}
```

- `text.banner`: one line for the home promo. `text.share`: the share sheet message (append the code and `share_url`). `text.rules[]`: the rules page.
- With referrals switched off, `text.banner` and `text.rules` say rewards are paused and `config` is all zeros (from the code, not captured).
- `lifetime_earned_naira` and each `recent_activity[].amount_naira` are now the amounts **actually paid**, so an admin changing the reward does not change past figures.
- `text` is new: an older backend does not send it, so keep a fallback built from `config`.

## App: weekly task switched off

`tasks[]` no longer lists it, and claiming it answers 404 (`captures/18`):

```json
{
  "code": "EARN_TASK_NOT_FOUND",
  "message": "This task is not available.",
  "details": null
}
```

## Admin console

Auth: the admin session cookie and `X-CSRF-Token` on writes, as every admin route. `GET` needs `settings.view`. A change needs `settings.limits.request`, a fresh second factor (403 `STEP_UP_REQUIRED` otherwise, from the code, not captured), and a second admin with `settings.limits.approve`.

### `GET /api/v1/admin/rewards`

`data` has `switches`, `settings`, `cashback_rules`, `preview`. `captures/14` (`settings` and `cashback_rules` trimmed to one item each):

```json
{
  "switches": {
    "cashback": true,
    "weekly_tasks_and_bonuses": true,
    "referrals": true
  },
  "settings": [
    {
      "key": "REFERRAL_REWARD_REFERRER_NAIRA",
      "description": "Referral reward the inviter gets for each friend (NGN)",
      "type": "int",
      "value": "100",
      "default": "100",
      "is_default": false,
      "min": "1",
      "max": "5000",
      "choices": null,
      "group": "rewards",
      "needs_approval": true,
      "request_permission": "settings.limits.request",
      "pending_approval_id": null,
      "updated_at": "2026-12-14T16:05:04.636201+00:00"
    }
  ],
  "cashback_rules": [
    {
      "service_key": "airtime",
      "label": "Airtime",
      "mode": "percent",
      "enabled": true,
      "rate": "1.50",
      "min_amount": "0.00",
      "daily_cap": "150.00",
      "monthly_cap": null,
      "max_commission_share": "0.50",
      "cap_group": "airtime_data",
      "shares_caps_with": [
        "Data"
      ],
      "can_enable": true,
      "pending_approval_id": null
    }
  ],
  "preview": {
    "referral_ladder": [
      {
        "count": 1,
        "reward": "100.00",
        "bonus": false,
        "bonus_reward": "0.00"
      },
      {
        "count": 3,
        "reward": "300.00",
        "bonus": false,
        "bonus_reward": "0.00"
      },
      {
        "count": 5,
        "reward": "1000.00",
        "bonus": true,
        "bonus_reward": "500.00"
      },
      {
        "count": 10,
        "reward": "1500.00",
        "bonus": false,
        "bonus_reward": "0.00"
      }
    ],
    "referral_rules": [
      "You get ₦100 for each friend who signs up with your code and pays a bill of ₦1,000 or more.",
      "Your friend gets ₦50 at the same time.",
      "One off bonus on top: ₦500 when 5 friends qualify. Bonuses go into Earn. You do not get one you had already passed when it started.",
      "Each person can only be referred once."
    ],
    "cashback_lines": [
      "Airtime: up to 1.5% of what you pay, up to ₦150 a day together with Data.",
      "Data: up to 2% of what you pay, up to ₦150 a day together with Airtime.",
      "Electricity: up to ₦50 on each token of ₦5,000 or more.",
      "Cable TV: up to 1% on each renewal.",
      "Paid into Earn when the payment succeeds. Removed if it is reversed or refunded."
    ],
    "tasks": [
      {
        "id": "first_transfer",
        "title": "Make your first transfer",
        "hint": "Send ₦1,000 or more to someone else this week.",
        "reward": "50.00"
      }
    ]
  }
}
```

- `switches` are server switches (env, and `REFERRAL_ENABLED`). A term takes effect only where its switch is on; show this, the admin cannot change them.
- `settings[].key` for this screen: `REFERRAL_REWARD_REFERRER_NAIRA`, `REFERRAL_REWARD_REFEREE_NAIRA`, `REFERRAL_MIN_TX_AMOUNT_NAIRA`, `REFERRAL_DAILY_CAP`, `REFERRAL_LIFETIME_CAP_NAIRA`, `EARN_REFERRAL_MILESTONES`, `EARN_TASK_FIRST_TRANSFER_ENABLED`, `EARN_TASK_FIRST_TRANSFER_REWARD_NAIRA`, `EARN_TASK_MIN_TRANSFER_NAIRA`.
- Traps: values are **strings**. `is_default` is false for the referral keys even when the value equals `default` (the database was seeded with them). `REFERRAL_REWARD_REFEREE_NAIRA` may be `0` (no welcome amount). `EARN_REFERRAL_MILESTONES` is `friends:amount` pairs, `""` for none; `min` and `max` are null.
- `cashback_rules[].daily_cap` and `monthly_cap` are **shared** by the services in `shares_caps_with`: changing one changes all of them. `rate` is a percent for `mode: "percent"` and naira for `"flat"`. `can_enable: false` means cashback is not built for that service: do not offer the switch.
- `preview` is exactly what users read with today's approved values.

### Change a referral, bonus or task term: `PUT /api/v1/admin/settings/{key}`

Unchanged route: `{"value": ..., "reason": "..."}` answers 202 with an approval. Bounds errors (`captures/05`, `06`):

```json
{
  "code": "SETTING_INVALID",
  "message": "Must be at least 1.",
  "details": {
    "key": "REFERRAL_REWARD_REFERRER_NAIRA"
  }
}
```

```json
{
  "code": "SETTING_INVALID",
  "message": "Friends must be between 2 and 1000.",
  "details": {
    "key": "EARN_REFERRAL_MILESTONES"
  }
}
```

A new or moved bonus is **not backdated**: it is paid, within an hour of the friend qualifying, only to people who reach that count after the change is approved. Say so before the admin confirms. Changing the amount of an existing count keeps its start date, so someone who reached it after that date and is not yet paid gets the new amount.

### Change a cashback line: `PUT /api/v1/admin/rewards/cashback/{service_key}`

Send only the fields that change: `enabled`, `rate`, `min_amount`, `daily_cap`, `monthly_cap`, plus `reason`. A cap sent as `null` removes it. Always 202 (`captures/11`):

Request body:
```json
{
  "rate": "1.5",
  "daily_cap": "150",
  "reason": "capture"
}
```
Response:
```json
{
  "success": true,
  "data": {
    "approval_required": true,
    "approval": {
      "id": "d0115b6b-135c-4768-8313-f0adfde03910",
      "action_type": "cashback.rule.update",
      "summary": {
        "cashback_line": "airtime",
        "mode": "percent",
        "rate": "1.50",
        "daily_cap": "150.00"
      },
      "redacted": false,
      "status": "pending",
      "reason": "capture",
      "requested_by": {
        "id": "f4cbff7a-2aa4-4224-aea5-d8bf9be5030e",
        "email": "maker@rewards.example.com",
        "full_name": "Rewards Capture"
      },
      "requested_at": "2026-12-14T16:05:12.613325+00:00",
      "expires_at": "2026-12-15T16:05:12.613325+00:00",
      "decided_by": null,
      "decided_at": null,
      "decision_reason": null,
      "self_approved": false,
      "executed_at": null,
      "you_can_approve": false,
      "you_can_reject": true
    }
  },
  "error": null,
  "request_id": "39169a207b8c4aedbe3d85cead3a3479"
}
```

Errors (`captures/09`, `10`):

```json
{
  "code": "CASHBACK_RULE_INVALID",
  "message": "Cashback for this service is not built yet, so it stays off.",
  "details": {
    "field": "enabled"
  }
}
```

```json
{
  "code": "SETTING_UNCHANGED",
  "message": "That is already the current value.",
  "details": null
}
```

404 `CASHBACK_RULE_UNKNOWN` for an unknown `service_key`, and 409 `APPROVAL_ALREADY_PENDING` for the same change asked twice (both from the code, not captured here; the first is covered by tests).

Approval actions: the new `action_type` is `cashback.rule.update` (summary: `cashback_line` plus the changed fields); approve and reject through the existing approvals routes.

## Verified

| Behaviour | Verified live (local app) |
|---|---|
| Defaults: no bonus, ladder 100 / 300 / 500 / 1000 | Yes (`01`, `02`) |
| `text` on `/users/me/referral` | Yes (`03`) |
| Support role refused | Yes (`04`) |
| Bounds and milestone format errors | Yes (`05`, `06`) |
| Two admin approval of a bonus and of a cashback change | Yes (`07`, `08`, `11` to `13`) |
| Card cannot be enabled; unchanged value refused | Yes (`09`, `10`) |
| New rate, shared cap and bonus reach `/earn` | Yes (`14`, `15`) |
| Task switched off | Yes (`16` to `18`) |
| Bonus actually paid by the sweep; not backdated; clawback and lifetime cap at paid amounts; paused referrals | No, tests only (not backdated also checked on a scratch Postgres) |
| Staging | Not yet deployed |
