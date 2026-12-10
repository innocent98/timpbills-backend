# SOP: cashback engine and Earn ledger (Earn step C2, 2026-12-10)

## What shipped
A bill that succeeds now puts its cashback into the user's Earn pot, as one `earnings` row. The amount is the cashback rule's rate, clipped to half of the commission VTPass really paid on that bill (stored by C1), then to the daily and monthly caps. No money moves: the pot is paid out only when the user moves it (C3). Off until `CASHBACK_ENABLED=true`.
- **Branch:** `feature/cashback-c2`, PR to `develop`.
- **Plan:** `docs/superpowers/plans/2026-12-10-sogo-betting-epin.md` section 8 (C2; defaults N11, N14 approved).

## Why
The handoff Earn tab pays cashback on bills. Cashback is funded from VTPass commission, and our captures show the handoff rates are at or over what VTPass pays (airtime 2% against a 3.5% commission gives the user 57% of it). The engine must never pay more than half of what we earn on a bill, and never guess a commission it does not have.

## How
| Decision | Why / rejected alternative |
|---|---|
| `cashback = min(rate x bill value, 0.50 x stored commission)`, then caps | Plan 8.3. The handoff rates become ceilings; half the commission stays ours |
| No stored commission on the bill means **no cashback** | Data and electricity commission were never captured. Rejected: a default rate |
| Bill value = `amount - fee`, or the delivered amount on a partial delivery | Our own fee is not a bill; the undelivered part was refunded |
| Caps per **cap group** (`airtime` and `data` share `airtime_data`, ₦200 a day), counted over accrued and moved rows, never void, by the bill's **purchase day in Lagos** (`tx.created_at`) and month | Handoff caps. A string `lagos_day` column (`YYYY-MM-DD`) keeps the cap query one indexed range on Postgres and SQLite. A bill bought at 23:59 and confirmed after midnight uses the earlier day; caps still hold per bucket |
| A cap group uses the **tightest** daily and monthly cap among its rules | Review finding: with different caps on airtime and data the group limit would depend on which service was bought |
| Electricity minimum compared with the bill value **after our fee** | Conservative; the app copy must read "tokens of ₦5,000 or more" for the token value, which is what we compare |
| Pure `quote()` for the arithmetic; `CashbackService.compute(tx)` reads rule and usage, writes nothing; `accrue(tx)` writes | Arithmetic tested without a database; compute reusable by the receipt and admin later |
| `accrue` takes the user's wallet row lock before the cap check, re-checks for an existing row, inserts inside a savepoint | Two bills finishing at once cannot both slip under a cap. The unique key `(user_id, kind, source_reference, period_key)` is the last line against a double accrual |
| Hook `_maybe_accrue_cashback` in `apply_provider_result`, after the success commit and the referral hook; never raises | Every VTPass success path (sync purchase, webhook, reconcile, admin requery) goes through it. An Earn fault must not 500 a paid bill |
| Eligible: airtime, data, electricity, cable (not Showmax). Card rule seeded **off** | Plan 8.3. Education, Showmax, gift cards, betting, ePIN, international airtime and transfers never earn |
| Amounts rounded down to the kobo | We never pay a fraction above the rule |
| `CASHBACK_ENABLED` env flag, default off | Kill switch; off stops new accruals, rows already in a pot stay |

### Seeded rules (migration `202612210001`)
| service_key | mode | rate | min bill | cap group | daily cap | monthly cap | enabled |
|---|---|---|---|---|---|---|---|
| airtime | percent | 2 | 0 | airtime_data | 200 | none | yes |
| data | percent | 2 | 0 | airtime_data | 200 | none | yes |
| electricity | flat | ₦50 | 5,000 | electricity | none | none | yes |
| cable | percent | 1 | 0 | cable | none | none | yes |
| card | percent | 1 | 0 | card | none | 1,000 | **no** |

`max_commission_share` is 0.5 on every row. `rate` for percent rules is a percentage (2 means 2%).

## What's involved
| Area | Path |
|---|---|
| Models | `app/db/models/earning.py` (`CashbackRule`, `Earning`, enums `CashbackMode`, `EarningKind`, `EarningStatus`) |
| Migration | `alembic/versions/202612210001_cashback_rules_earnings.py` (revises `202612190001`), seeds the rules |
| Engine | `app/services/cashback_service.py` (`quote`, `service_key_for`, `bill_value`, `stored_commission`, `lagos_day`, `CashbackService`) |
| Hook | `app/services/bill_service.py` `_maybe_accrue_cashback`, called in `apply_provider_result` |
| Config | `app/core/config.py` `CASHBACK_ENABLED`, `TASKS_ENABLED` (both default off; tasks used from C4) |

`earnings` columns: `kind` (cashback, referral, milestone, task), `status` (accrued, moved, void), `source_reference` (the bill reference for cashback), `period_key` (empty for cashback), `service_key`, `cap_group`, `lagos_day`, `detail` (outcome, bill value, rate amount, commission, commission cap), `moved_at`, `moved_tx_id`, `void_reason`.

## Verification
- `tests/services/test_cashback_service.py`: the quote (clip to half the commission, no commission, flat electricity minimum, daily and monthly caps, shared group, rounding, eligibility, Showmax), accrual (idempotent, off by default, airtime and data sharing ₦200, void rows not using the cap, pending and education bills), and the real path: the C1 airtime capture (₦50 at 3.5%) through `apply_provider_result` accrues ₦0.87; an accrue fault leaves the bill a success; a failed bill accrues nothing. The seed is read from the migration so test and migration cannot drift.
- Migration round trip on Postgres 16: upgrade, downgrade one, upgrade; one head; seed rows as in the table above.
- ruff check clean; `tests/services/test_bill_service.py` and `test_provider_commission.py` still pass. CI runs the full suite.
- **Opus review (money rules): no blockers.** Confirmed rounding never over-pays, the wallet lock serialises cap checks on Postgres READ COMMITTED, only the winning finaliser reaches the hook, every bill success path (sync, webhook, reconcile, admin requery) goes through `apply_provider_result`, and the hook's rollback discards nothing of the caller's. Fixed: tightest cap per group. Taken to C3: a missed accrual is never retried. Postgres race test added: `tests/pg/test_cashback_race.py` (the same bill accrued twice at once pays once; two bills at once never pass the daily cap together). Removing the wallet lock makes the cap test fail, so it guards the lock.
- No endpoint in this step, so the FE guide (`docs/fe-integration-guide-earn.md`) only states what is coming.

## Operate / roll back
- Turn on: `CASHBACK_ENABLED=true` in the environment's env (staging first, through an env PR). Read stored commission per service first (C1 SOP query).
- Change a rate: update the `cashback_rules` row (no admin screen yet). Turning a rule `enabled=false` stops it at once.
- Roll back: set the flag off (rows stay), or revert the PR and downgrade `202612210001` (drops both tables; only safe before C3 pays anything out).

## Follow-ups
- **A failed accrual is not retried yet** (lock timeout, DB blip): it underpays, never overpays. C3 adds a sweep over recent successful bills with no earnings row.
- Postgres test for two concurrent accruals of one user.
- C3: move to balance (`POST /earn/move`), void on refund, `reward_clawback`, monthly budget alarms, admin line "cashback paid vs commission earned".
- C4: `GET /earn` with rule lines generated from `cashback_rules`, referral milestones, weekly tasks.
- Admin editing of `cashback_rules` (today: SQL only).
- Real data, electricity and cable commission rates from production before those rules matter.
