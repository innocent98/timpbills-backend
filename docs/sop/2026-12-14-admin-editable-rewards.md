# SOP: admin editable rewards, invite gifts removed (2026-12-14)

**PR:** `feature/admin-rewards` to `develop`. **FE guide:** `docs/fe-integration-guide-rewards.md`.

## Why

The owner expects ₦100 per friend, so 3 friends is ₦300. The code also paid one off bonuses of ₦3,000, ₦5,000 and ₦15,000 at 3, 5 and 10 friends (copied from a mockup that assumed ₦1,000 per friend). And no reward term could be changed by an admin.

## What changed

| Area | Change |
|---|---|
| Bonuses | None by default. The mechanism stays; an admin can add them |
| Ladder | 1, 3, 5, 10 friends show the running total (₦100, ₦300, ₦500, ₦1,000) |
| Admin terms | Per friend, welcome amount, minimum bill, daily and lifetime caps, bonus list, weekly task reward, minimum and on/off: `app_settings` keys in `EDITABLE_SETTINGS` (group `rewards`), two admin approval |
| Cashback | New approval action `cashback.rule.update`: rate, minimum, caps, on/off. Caps write every rule of the cap group. Mode and commission share are not editable |
| Endpoints | `GET /admin/rewards`, `PUT /admin/rewards/cashback/{service_key}` |
| App text | `GET /users/me/referral` sends `text`; `/earn` lines carry `services` and `rate_label` |
| Migration | `202612280001`: `referrals.referrer_reward_amount`, `referee_reward_amount`, backfilled for paid rows |

## Problems that editable amounts would have opened (fixed here)

- A clawback took back **today's** reward, not the one paid. Raising the reward would have debited users more than they got.
- The lifetime cap and "earned so far" repriced old referrals at today's reward.
- `earned_total` on `/earn` was 0 for Paystack wallets (it summed reward transactions, which that rail does not write). It now sums the referral rows.
- Enabling the card cashback rule would have advertised cashback the engine never pays. It is refused.
- Airtime and data share a line: different rates would have printed one rate for both. Lines now split by rate.

## Rules to know

- Server code: terms and wording in `app/services/reward_settings.py`, cashback changes in `app/services/cashback_rule_service.py`.
- Adding a bonus pays it, at the next hourly sweep, to everyone who already has that many friends (counted from `EARN_MILESTONES_FROM`). Each user gets each count once; removing and adding it again does not pay twice.
- Bonuses already paid on test accounts are not clawed back.
- `CASHBACK_ENABLED` and `TASKS_ENABLED` stay environment switches.
- `REFERRAL_TRIGGER` and the transfer rule's numbers are still not admin editable.

## Verify and roll back

Touched tests on Python 3.11, migration up, down and up on a scratch Postgres with a backfill check, live captures. To roll back, revert the merge and `alembic downgrade -1` (drops the two columns). Terms set by admins stay in `app_settings` and `cashback_rules`; old code reads the referral keys and would ignore the new ones, and would bring back the ₦3,000 / ₦5,000 / ₦15,000 defaults unless `EARN_REFERRAL_MILESTONES` has a row.
