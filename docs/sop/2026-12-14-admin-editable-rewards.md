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
- Adding or moving a bonus would have paid it backdated, in one sweep, to everyone already past the count.
- The daily and lifetime caps skipped rows where the inviter was paid but the friend was still waiting on a wallet limit, and the history list showed ₦0 for them. Both now count those rows. (This one predates the change.)

## Rules to know

- Server code: terms and wording in `app/services/reward_settings.py`, cashback changes in `app/services/cashback_rule_service.py`.
- A bonus is not backdated. Applying a bonus change writes the start time of each count to `EARN_REFERRAL_MILESTONES_SINCE`; a user who already had that many qualified friends then is never paid it and does not see it. So moving a bonus from 3 to 4 cannot pay the same people again. A hand edited list with no start time behaves as before (pays everyone qualified).
- Each user gets each count once. Removing a count and adding it again restarts its start time.
- A friend who qualifies over the lifetime cap is voided for good; raising the cap later does not pay them.
- Bonuses already paid on test accounts are not clawed back.
- `CASHBACK_ENABLED` and `TASKS_ENABLED` stay environment switches.
- `REFERRAL_TRIGGER` and the transfer rule's numbers are still not admin editable.

## Verify and roll back

Touched tests on Python 3.11, migration up, down and up on a scratch Postgres with a backfill check, the bonus start rule run on Postgres, live captures.

Roll back: revert the merge and `alembic downgrade -1` (drops the two columns). The migration leaves an empty `EARN_REFERRAL_MILESTONES` row on purpose, so the old code does not bring back the ₦3,000 / ₦5,000 / ₦15,000 defaults. Terms set by admins stay in `app_settings` and `cashback_rules`. Old code reads the referral keys, ignores the task keys and the bonus start times (so a bonus added before a rollback would be backdated by the old code: empty the list first), and credits ₦0 if the welcome amount was set to 0.

## Follow-ups

- A lifetime cap lowered by an admin voids later referrals permanently.
- Nothing sets `clawback_pending`, so "We reverse both rewards" style copy may not be true.
