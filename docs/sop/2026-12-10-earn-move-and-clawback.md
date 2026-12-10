# SOP: Earn move to balance, removal on refund, clawback, alarms (Earn step C3, 2026-12-10)

## What shipped
- `POST /earn/move`: the whole Earn pot is paid into the wallet as **one** `reward` transaction (`meta.kind="earnings_move"`, title "Earnings moved to balance").
- A refunded bill loses its cashback: voided if still in the pot, or taken back from the balance by a `reward_clawback` transaction (title "Cashback reversed") if already moved.
- An hourly Earn sweep: cashback the success hook missed is accrued, pending clawbacks are taken back. A daily alarm job.
- Every bill checked for cashback now leaves one `earnings` row: a zero `void` marker (`void_reason` = the outcome, such as `no_commission`) when it earned nothing.
- Admin overview gains an `earn` line: this Lagos month's cashback against the commission it is funded from, marketing money against its budget.
- **Branch:** `feature/cashback-c3`, stacked on `feature/cashback-c2` (PR to `develop` after C2 merges). **Plan:** section 8.4 of `docs/superpowers/plans/2026-12-10-sogo-betting-epin.md`.

## Why
C2 fills the pot but nothing leaves it. The handoff Earn tab has a Move to balance button, and its rules promise cashback is "removed if the payment is reversed or refunded". Finance needs to see that cashback stays under half of the commission, and marketing money under its monthly budget (default ₦500,000).

## How
| Decision | Why / rejected alternative |
|---|---|
| One commit: wallet row lock, then the user's accrued rows `FOR UPDATE`, one reward tx, credit or staged transfer, rows `moved` with `moved_tx_id` | A row is paid once or not at all. Rejected: one reward tx per earning (noisy history, many Anchor transfers) |
| Paystack wallet: `WalletService.credit(commit=False, expected_provider=paystack)`, tx `success`. Anchor wallet: KYC headroom pre-check (`projected_cap_headroom`), tx `processing`, `stage_credit(BookPurpose.reward)` | Same rails as `pay_reward` for referrals. `WalletProviderChanged` retries once on the new rail, then `EARN_MOVE_RETRY` |
| Over the KYC cap: nothing moves, 422 `EARN_WALLET_CAP` | Money stays in the pot; the user upgrades and taps again |
| `Idempotency-Key` required, no PIN | Same replay rules as purchases; money only enters the user's own balance |
| Refund hook in `refund_router.credit_refund_ex`, when the refund row is first created, inside the refund's transaction and wallet lock | Every refund credit site goes through it (bill failure, admin manual refund, reconcile, webhooks). A partial delivery refund comes before success, so it never voids; the cashback is computed on the delivered part |
| `accrue` refuses a bill that already has a (non partial) refund, checked before and again after the wallet lock | Closes the window where a refund commits between the check and the lock (automated review finding) |
| Moved and then refunded: `clawback_status=pending`; the sweep debits the wallet with a `reward_clawback`, deferred while the balance is short; Anchor wallets get a staged user to Master debit (`BookPurpose.clawback`) and are marked `done` once it settles | Same pattern as referral clawbacks: no negative balances, never debited twice |
| Clawback is a **checked** debit, not a forced one (pockets P2 rule: every wallet debit is a checked spend or names a forced cause) | Taking cashback back can wait, so it never takes money on hold, in a savings pocket or already promised to Anchor. Pre-check: `spendable_now` on Anchor, `available_balance` on Paystack, then `debit(respect_holds=True)` under the row lock. Short of free money it waits (`short`) and the hourly sweep retries; never a negative balance, never a dip into pockets. Rejected: `ForcedDebit` (that path covers a shortfall from pockets). Known window: an Anchor purchase checking `spendable_now` at the same instant as the stage (the stage holds the wallet row lock, the purchase the Redis money lock); a mirror disagreement there falls to the existing forced mirror path with its ops alert |
| Clawback waits while the wallet is migrating to Anchor, and stops after `MAX_CLAWBACK_FAILURES` (3) failed Anchor attempts per earning with `ops_alert kind=earn_clawback_stuck` (report key `stuck`). Attempts are found by an SQL filter on `meta.earning_id` | Opus review of the checked clawback: mid migration the mirror counts money Anchor does not hold yet, and a refusing Anchor would otherwise get a new failed attempt (and a failed history row) every hour |
| **No "failed move" revert.** An Anchor credit is rescheduled until it lands (`_reschedule_credit`), so a committed move is always paid | Opus review of C3: a revert sweep would put rows back in the pot while the queued credit still lands (double pay) |
| Retry sweep for missed accruals over the last 3 days, `NOT EXISTS` an earnings row, oldest first | Opus review of C2: a failed hook was never retried. The zero `void` marker per checked bill keeps bills that earned nothing out of the retry set (C3 review: they would fill every batch) |
| Clawback only once the move tx is `success`; all pending clawbacks are visited, oldest first | C3 review: never take back cashback that has not landed; deferred rows must not crowd out newer ones |
| Commission for the month summed in SQL from `meta.provider_commission.computed_amount` | C3 review: the overview runs it on every load |
| Move is open to restricted users | Money only enters the user's own wallet, same as referral rewards (`pay_reward`). Suspended and closed users cannot sign in |
| No push for a move (`_notify_credit` skips `meta.kind=="earnings_move"`) | The referral push copy would be wrong; the user sees the result on screen |
| Alarms: cashback given above `EARN_CASHBACK_ALARM_SHARE` (0.50) of commission, marketing (referral, milestone and task earnings plus referral rewards paid directly) above `EARN_MARKETING_BUDGET_MONTHLY_NGN` (500,000) | ERROR log `ops_alert kind=earn_...` once a day at 08:20 Lagos (Sentry), and `alarms` in the admin overview at any time |

## What's involved
| Area | Path |
|---|---|
| Service | `app/services/earn_service.py` (`EarnService.move`, `pot`, `reaccrue_missed`, `process_clawbacks`, `month_summary`, `check_alarms`; `on_bill_refunded`) |
| Endpoint | `app/api/v1/endpoints/earn.py` (`POST /earn/move`), registered in `app/api/v1/api.py` |
| Refund hook | `app/services/refund_router.py` `_remove_cashback` |
| Accrual guard | `app/services/cashback_service.py` `_reversed` |
| Push | `app/services/anchor_money_service.py` `_notify_credit` |
| Sweep | `app/workers/tasks/earn_tasks.py`, beat `earn-sweep-hourly` (minute 17) and `earn-alarms-daily` (07:20 UTC) in `app/workers/celery_app.py` |
| Admin | `app/services/admin_service.py` `overview()["earn"]` |
| Migration | `alembic/versions/202612210002_earnings_clawback.py` (`earnings.clawback_status`, `clawback_tx_id`; amount check becomes `amount > 0 or (amount = 0 and status = 'void')`) |
| Config | `EARN_CASHBACK_ALARM_SHARE`, `EARN_MARKETING_BUDGET_MONTHLY_NGN` |

## Verification
- `tests/services/test_earn_service.py` (23, with the clawback against a pocket and against a hold on both rails, waiting during a migration, and stopping after three failed Anchor attempts): move on both rails, KYC cap, void rows, no push for a move, refund before and after the move, refunded bill never accrues, partial delivery still accrues, clawback done and deferred, clawback waits for an Anchor move to land, Anchor clawback staged then done, missed accrual retried, a bill that earned nothing marked and not re-quoted, month bounds, summary and alarms, admin overview line.
- **Opus review (money out): no blockers.** Fixed: the failed-move revert removed (double pay), `_reversed` re-checked under the lock (also flagged by the automated review), the retry set and clawback batch fixed, clawback waits for the move, commission summed in SQL, per-step fault isolation in the sweep, idempotency key released on any fault. Open: alarm math counts clawed-back cashback as given and commission of refunded bills.
- `tests/api/test_earn_move.py` (3): success and replay, empty pot, missing key.
- Bounded related set passing: `test_cashback_service`, `test_create_refund`, `test_admin_overview`, `test_bill_service`, `tests/api/test_admin_refunds.py`. ruff check clean.
- Migration upgrade, downgrade, upgrade on Postgres 16; one head (`202612210002`).
- Live on the local app (Postgres, Redis, fake providers): `docs/fe-integration-captures/earn-local/captures/` via `capture_earn.py`; what ran in process is labelled in each capture.

## Operate / roll back
- No flag of its own: the endpoint answers for everyone, but a pot only fills while `CASHBACK_ENABLED` (C2) or `TASKS_ENABLED` (C4) is on. Moving stays possible with the flags off.
- Watch: the `earn sweep` log line each hour (`reaccrued`, `clawbacks` with `done`, `staged`, `inflight`, `short`, `waiting`), and `ops_alert kind=earn_` errors.
- Roll back: revert the PR and downgrade `202612210002`. Moved earnings keep their reward transactions; pending clawbacks stop being collected.

## Follow-ups
- Alarm math: exclude clawed-back cashback and commission of refunded bills.
- Net pending clawbacks against the pot at the next move, so a user with no balance still repays from future earnings.
- `month_summary` reads the month's bills in Python to sum commission; move to a JSON sum in SQL when volume grows.
- Postgres concurrency test (two moves, move against refund).
- Admin screen to edit `cashback_rules` and the budget.
- A clawback that never finds enough free money stays `pending` with an hourly WARNING and no alert; escalate after a set age (Opus nit).
- An Anchor clawback's completion debit (shared Anchor code) skips the hold check: a hold placed between stage and settle can end up larger than the available balance. Pre-existing for every staged debit (Opus nit).
- Anchor purchase against a clawback stage at the same instant: re-check in `_settle_clawback_locked` (logged by the lead as its own follow-up with an Opus review).
