# SOP: Earn tab view, weekly tasks, referral milestones and transfer rule (Earn step C4, 2026-12-10)

## What shipped
- `GET /earn`: the whole Earn tab in one call. It returns pot totals, the cashback rule lines, the referral card (code, counts, milestone strip, rules) and this week's tasks.
- `POST /earn/tasks/{task_id}/claim`: puts a done weekly task's reward into the pot. The only task live today is "Make your first transfer" (₦50).
- Referral milestone bonuses: ₦3,000 at 3 qualified friends, ₦5,000 at 5 and ₦15,000 at 10. They are paid into the pot by the hourly Earn sweep, under `TASKS_ENABLED`.
- The referral transfer rule from the handoff: a friend's first transfer of ₦5,000 or more to someone else, within 30 days of signing up. It is selectable with the AppSetting `REFERRAL_TRIGGER` (`bill`, the default, `transfer` or `both`) and credited by the hourly Earn sweep.
- Every line of rate and reward copy on the screen is generated from `cashback_rules` and the live settings.
- **Branch:** `feature/cashback-c4`, stacked on `feature/cashback-c3`. **Plan:** sections 8.1 and 8.4 of `docs/superpowers/plans/2026-12-10-sogo-betting-epin.md`.

## Why
C2 and C3 fill and empty the pot, but the app had no way to see it. The handoff Earn tab has three more parts: cashback rules, a referral card with milestones, and weekly tasks. Each part needs a backend contract that never promises more than the engine pays.

## Decisions (approved by Adebayo, 2026-12-10 09:56, "approve all")
| ID | Decision |
|---|---|
| D1 | `REFERRAL_TRIGGER` AppSetting with `bill`, `transfer` or `both`. The default is `bill` (today's rule) |
| D2 | Milestone bonuses are ₦3,000, ₦5,000 and ₦15,000 at 3, 5 and 10 qualified friends. They go into the Earn pot behind `TASKS_ENABLED` and count toward the ₦500,000 monthly marketing alarm (C3) |
| D3 | Per friend referral rewards keep going straight to the wallet through `pay_reward`. Lifetime referral earnings are reported separately (`referral.earned_total`), and `totals.referral` stays 0 |

## How
| Decision | Why / rejected alternative |
|---|---|
| One `GET /earn` for the whole tab | One round trip per screen and one consistent snapshot. Rejected: separate pot, referral and task endpoints |
| Cashback lines read "up to", generated from enabled `cashback_rules`, one line per cap group with the tightest caps | Each bill's cashback is also capped at half of its commission (C2), so a fixed rate would be a broken promise. This is a **deliberate gap from the handoff**, flagged in the FE guide |
| Tasks are a fixed list in code (`TASKS`). Tasks whose feature does not exist (Night Shield, savings pocket) are not listed | No admin needs to edit tasks yet. Listing tasks that cannot be completed would show the user something they cannot finish |
| A claim is one `task` earnings row with `period_key` = the Lagos ISO week. The existing unique key `(user_id, kind, source_reference, period_key)` makes it once per task per week | No new table. The database refuses a double claim, so the endpoint needs no `Idempotency-Key` |
| Abuse controls for tasks: a verified BVN (`bvn_bidx`), an account at least 24 hours old, and a transfer of at least `EARN_TASK_MIN_TRANSFER_NAIRA` (₦1,000) to **someone else**. That means another user (a P2P counterparty, which is a different BVN), or a bank account whose name shares fewer than two words with the user's name | Stops self transfers and fresh throwaway accounts from farming ₦50 a week. Rejected: matching on account number (the user's own accounts at other banks are unknown) |
| Milestone bonus = `milestone` row with `source_reference="referrals:<N>"`, accrued by the sweep for every milestone reached. Qualified = referral status `credited` or `referee_cap_pending`, created on or after `EARN_MILESTONES_FROM` (Lagos date, default 2026-12-10) | Idempotent, so a re-run is harmless. A friend counts once the referrer was paid for them. The start date stops the first sweep after launch from paying bonuses for older referrals (review finding). A bonus already paid is not reversed if a referral behind it is clawed back later (accepted) |
| Per friend referral rewards still go straight to the wallet through the existing `ReferralService`. `totals.referral` stays 0 and `referral.earned_total` reports them | Leaves the tested referral money path alone. Rejected for now: routing them through the pot (needs a decision and a change to the referral clawback) |
| Referral transfer rule runs in the hourly sweep: pending referrals inside the window whose friend has a verified BVN and a candidate transfer (an `EXISTS`, so rows that cannot qualify never fill the batch). The friend's first successful `p2p_sent`/`bank_transfer` of the minimum, settled for `REFERRAL_TRANSFER_SETTLE_HOURS` (24) and sent to someone other than the friend **and other than the referrer**, then goes to `ReferralService.attempt_credit` (row lock, idempotent) | No change to the live transfer paths. The cost is up to an hour of delay, which the guide tells the FE to surface. The bill hook (`bill_service._maybe_credit_referral`) is skipped when the trigger is `transfer` |
| Review fixes (Sonnet review and the automated security review) | Money passed back to the referrer (P2P, or a bank account in the referrer's name) no longer qualifies. Unsettled transfers wait 24 hours, so a reversal is seen first. The batch query no longer starves newer referrals. No retroactive milestones. The task has a minimum amount |
| Device matching for referral abuse is not in C4 | It belongs with the AML device data (#135, now merged) |

## What's involved
| Area | Path |
|---|---|
| Program service | `app/services/earn_program.py` (`EarnProgram.tasks`, `claim`, `award_milestones`, `credit_transfer_referrals`, `referral_view`; `cashback_lines`, `earn_view`, `lagos_week`, `is_transfer_to_someone_else`) |
| Endpoints | `app/api/v1/endpoints/earn.py` (`GET /earn`, `POST /earn/tasks/{task_id}/claim`) |
| Bill referral hook | `app/services/bill_service.py` `_maybe_credit_referral` (skips when `REFERRAL_TRIGGER=transfer`) |
| Sweep | `app/workers/tasks/earn_tasks.py` gains the steps `referrals_credited` and `milestones` |
| AppSettings (all optional, with defaults) | `EARN_REFERRAL_MILESTONES` (`3:3000,5:5000,10:15000`), `EARN_MILESTONES_FROM` (`2026-12-10`), `EARN_TASK_MIN_TRANSFER_NAIRA` (1000), `REFERRAL_TRIGGER` (`bill`), `REFERRAL_MIN_TRANSFER_AMOUNT_NAIRA` (5000), `REFERRAL_QUALIFY_WINDOW_DAYS` (30), `REFERRAL_TRANSFER_SETTLE_HOURS` (24) |
| Flags | `TASKS_ENABLED` (tasks and milestone bonuses), `CASHBACK_ENABLED` (cashback lines). Both default off |
| Migration | None |

## Verification
- `tests/services/test_earn_program.py` (27). It covers:
  - the Lagos week boundary and naira formatting;
  - own name and other person transfers, including a reordered name with a middle name, and P2P;
  - task listing, claim once, weekly reset, transfers to yourself or last week not counting, and the BVN and 24 hour locks;
  - milestones paid once each, gated by the flag; the referral strip and rules text under both triggers;
  - the transfer trigger crediting a referral once settled, money sent back to the referrer not counting, no BVN not counting, the window, the bill trigger skipped under `transfer`;
  - milestones before the start date not counting, and the task minimum;
  - the sweep steps, cashback lines from the migration seed, and the full view.
- `tests/api/test_earn_view.py` (3): view with the flags off, claim once and then 409, claim errors.
- Bounded related set passing on the branch merged with `develop` (117 plus 1 xfail): earn, cashback, referral service, referral end to end, referral sweeper, referral endpoints, admin overview, AML tasks. `ruff check app tests` is clean.
- Reviews: a Sonnet review of the C4 commit and the automated security review. Both found the circular referral transfer; all should-fixes were applied (see How).
- Live on the local app (Postgres, Redis, fake providers, both flags on): `docs/fe-integration-captures/earn-local/captures/13` to `22` via `capture_earn.py`. What ran in process is labelled in each capture and in the guide's verification table.

## Operate / roll back
- **Before turning on `TASKS_ENABLED` in production, set `EARN_MILESTONES_FROM` to the launch day.**
- Turn tasks and milestones on per environment with `TASKS_ENABLED=true` (staging first, through the env PR). Turning it off hides tasks and stops new milestone bonuses. Rows already in the pot stay and can be moved.
- To switch the referral rule to the handoff's, set the AppSetting `REFERRAL_TRIGGER=transfer` (or `both`). No deploy is needed, and the referral card's `rules[0]` follows it.
- Watch: the hourly `earn sweep` log line now includes `referrals_credited` and `milestones`. Marketing spend (milestone and task rows) is already counted against the C3 budget alarm.
- Roll back: revert the PR. There is no migration. Task and milestone rows already accrued stay movable through `POST /earn/move`.

## Follow-ups
- Staging captures for the guide once C2 to C4 are on staging with both flags on (env PR).
- A decision on routing per friend referral rewards through the pot (`totals.referral`).
- Device matching for referral abuse, using #135's device data.
- A task reward is not taken back if the transfer behind it is reversed after the claim (₦50, once a week per verified BVN; accepted for now).
- Night Shield and savings pocket tasks, when those features exist.
