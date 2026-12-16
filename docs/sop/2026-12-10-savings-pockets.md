# SOP: Savings pockets on our own ledger (plan `2026-12-10-savings-pockets.md`)

> **Update 2026-12-15:** move back and delete are no longer unconditional: a customer may opt in to a free lock on a pocket (no fee, no penalty, 48 hour break). See `docs/sop/2026-12-15-pocket-free-lock.md`. Everywhere below that says money "always" moves back, read "unless the pocket is locked, and always with the flag off".

> Status: built task by task, one PR each to `develop`; nothing merged yet. Staging only, behind `POCKETS_ENABLED` (off). Decisions P1 to P15 approved at their defaults by Adebayo (2026-12-10 09:56); in particular **P1: no interest**, nothing anywhere mentions interest.

| Task | Branch | PR | State |
|---|---|---|---|
| P1 models, migration, settings, flag | `feature/pockets-models` | #148 | open |
| P2 pocket service, locks, `available_balance`, shortfall | `feature/pockets-ledger` | #151 | open; merge after #145 and #148 |
| P3 endpoints and wallet fields | `feature/pockets-api` | #154 | open; merge after #151 |
| P4 history, statement, spend, reports, deletion, facts | `feature/pockets-integrations` | #157 | open; merge after #154 |
| P5 admin read and nightly check | `feature/pockets-admin` | (this PR) | open; merge after #157 |

## What shipped

### P1: models, migration, settings, flag
- Tables `savings_pockets` and `savings_pocket_entries`, column `wallets.pockets_total`, transaction types `pocket_deposit` and `pocket_withdrawal`.
- The env flag `POCKETS_ENABLED` (default off) and three bounded app settings: `pockets_max_open` (10), `pocket_min_deposit` (₦100), `pocket_min_target` (₦1,000).
- No service, route or behaviour change yet: nothing reads or writes the new tables until P2 and P3.

### P2: pocket service, money lock, spendable balance, shortfall rule
- `PocketService` (`app/services/pocket_service.py`): create, edit, deposit, withdraw, close, with every refusal as a `PocketError(code, status, message)`. No route yet (P3).
- Spendable money everywhere is `available_balance = max(balance - held - pockets_total, 0)` (`WalletService`), and the Anchor send paths now check `spendable_now = available_balance - in_flight_outbound_total` (`AnchorMoneyService`).
- **Shortfall rule (P12)** inside `WalletService.debit`: a debit we could not refuse that leaves `pockets_total > balance` takes the gap from the newest pockets first, writes `shortfall` entries and `pocket_withdrawal` rows (`meta.reason = "balance_correction"`), flags each row for ops (`pocket_shortfall`) and sends one neutral push after commit.

### P3: endpoints and wallet fields
- Seven routes under `/api/v1/pockets` (`app/api/v1/endpoints/pockets.py`): list, detail with the newest 20 entries, create, edit, add money (PIN token and idempotency key), move back (idempotency key, no PIN), delete.
- `GET /wallet` adds `pockets_total` and `pockets_enabled`, and its `available_balance` now subtracts pockets.
- FE contract: `docs/fe-integration-guide-pockets.md`, built from 46 live captures (`docs/fe-integration-captures/pockets-local/`).

### P4: pocket moves are internal everywhere else
- History: `GET /transactions` and the detail carry a new `label` ("Saved to Rent", "Moved from Rent"); `null` for every other type.
- Statements (CSV, PDF and the months list) and the admin dashboard counts and volume leave pocket rows out, the same way they leave out the balance migration.
- Account deletion closes the user's (empty) open pockets in the deletion transaction.

### P5: admin read and nightly check
- `GET /admin/users/{user_id}/pockets` (`users.view`, audited as `user.pockets_view`): every pocket with its newest entries and three ledger flags.
- Nightly beat job `check-pocket-ledger-daily` (04:41 UTC). It checks that `pockets_total` equals the sum of open pockets, that each pocket equals the sum of its entries, and that `pockets_total <= balance`. It raises one ops alert per run that names ids only.

## Why
Users want to set money aside for a goal (rent, school fees, a phone). Anchor has no savings product we can use on the API, so the plan chose option A: **a pocket is an earmark in our database, not an account at Anchor.** `wallets.balance` keeps meaning the whole Anchor account, so reconciliation, the tier balance cap and every Anchor call are untouched. What the user may spend becomes `balance - held - pockets_total` (P2).

## How (key decisions)
- **Strings with CHECK constraints, not Postgres enums,** for colour, status and entry kind (as `transaction_facts` does). Adding a colour later is a constraint swap, not an `ALTER TYPE` that cannot be undone.
- **Colours are stored by name** (`violet, green, amber, pink, ink`); the hex values the app paints live in `POCKET_COLOUR_HEX` (`app/db/models/_enums.py`).
- **No database check of `pockets_total` against `balance`.** A debit we cannot refuse (a reconcile correction, a clawback) must still land; the P2 shortfall rule restores `pockets_total <= balance` in the same transaction. `pockets_total >= 0` and pocket `balance >= 0` are database checks.
- **Entries are append only.** A Postgres trigger refuses UPDATE and DELETE for every role (the nightly check proves each pocket equals the sum of its entries, so entries must not be rewritable). TRUNCATE is deliberately not blocked: entries reference `users`, so the pg test harness's `TRUNCATE ... CASCADE` reaches the table, and truncation is an operator act, never an app path. The plan asked for update and delete only.
- **Idempotency key unique per user** (`uq_pocket_entries_user_key` on `(user_id, idempotency_key)`), not globally: two users sending the same client key must not collide.
- **The flag is an env setting** (`POCKETS_ENABLED`, like `BILL_EPIN_ENABLED`), so turning it on in staging is an env PR to the lead. The three limits are app settings, changed through the AML approval flow (`settings.limits.request` / `.approve`); `setting_bounds.read_pocket_limits` re-checks bounds on read and falls back to the defaults on a bad stored value.
- **Transaction facts:** both pocket types map to direction `internal` in `DIRECTION_BY_TYPE` (nothing leaves the account), so the "every type has a direction" test stays whole. The `pocket:<uuid>` counterparty comes in P4.
- **Migration id `202612220001`** off develop's head `202612200003`, picked so it cannot collide with AML 6b (`202612200004`) or cashback (`202612210001`, `202612210002`). Whichever of these merges later re-points its `down_revision`.

### P2 decisions
- **Lock order, everywhere:** the per user Redis money lock (`anchor:money:<user>`, the one every send takes), then the wallet row `FOR UPDATE`, then pocket rows. A send and a deposit cannot interleave; the shortfall rule runs inside `debit` with the wallet row already locked. No deadlock path found in the Opus review.
- **In flight money counts.** A send whose outcome is unknown has not reached the mirror yet. `in_flight_outbound_total` adds book debits and P2P sends still `queued` or `sending` (not migration) and NIP rows still `sending` (amount plus stamp duty; the fee is its own book debit, already mirrored).
- **Silent holds and deposits (security review).** A deposit is capped by what the customer is shown (`available_balance(shown=True)`: balance minus the holds they were told about minus pockets) less in flight money. Refusing a free, reversible deposit at a silent hold would let the customer measure it (AML N5). The hold is not weakened: pocket money never leaves the account, and every spend checks the true `available_balance`. Every pocket answer carries the shown figure.
- **Flag off:** create, edit and deposit answer 403 `FEATURE_DISABLED`; withdraw and close still work, so turning the flag off never strands money (plan 9).
- **Access states:** `restricted` may still move money both ways (it stays in the account); `suspended` and `closed` get 423 `ACCOUNT_RESTRICTED`. Paystack wallets get 403 `POCKETS_NOT_AVAILABLE` (P13).
- **Idempotency:** deposit and withdraw replay on the per user key; the same key with another pocket, kind or amount is 409 `POCKET_KEY_REUSED`. If the money lock expired and two requests with one key race, the unique key fires at the flush and the loser answers as a replay.
- **Deviations from the plan:** `INSUFFICIENT_BALANCE` keeps the app's existing 402 (the plan said 422). There is no automated "reconcile correction" code path today (ops only acknowledge drift), so the debit hook covers every path that lowers the mirror.

### Opus review of P2 (685d69e) and what changed
| # | Finding | Outcome |
|---|---|---|
| 1 | A purchase started while another was still `sending` could spend pocket or held money (Anchor cannot see either) | Fixed: `spendable_now` on purchases, P2P and bank sends; test `test_purchase_counts_another_purchase_still_in_flight` (fails without the fix) |
| 2 | Same key race past the lock gave a raw 500 | Fixed: `_once` rolls back and replays |
| 3 | `max(total - take, 0)` hid ledger drift | Fixed: `_release_total` clamps but logs `ops_alert kind=pocket_ledger_drift` and flags the row |
| 4 | Comments promised a nightly check that does not exist yet | Reworded; the check is P5 |
| 5 | Amount and stamp duty debits gave two notices | Fixed: one notice per transaction, amounts summed (two entries stay: two real moves) |
| 6 | NIP fee counted twice in flight | Fixed in `in_flight_outbound_total`. 6b's `unmirrored_outbound` still counts the fee twice (its P2P gap was fixed in 6b's `fdb003b`): reported to the lead, not changed here |
| 7 | `1e30` gave a 500 | Fixed: `POCKET_*_INVALID` |
| 8 | A notice queued in a session closed without commit could fire later | Fixed: dropped on `after_transaction_end` |
| 9 | `create` kept the wallet lock on a non pocket error | Fixed: roll back on any error (also `update` and the money moves) |
| 10 | `close_empty_pockets` not called yet | P4 (account deletion) |
| 11 | `GET /wallet` must subtract pockets | P3 |

### Lead conditions on P2 (lead 11 and 12) and what changed
| Condition | What changed |
|---|---|
| One function subtracts everything not spendable | `WalletService.available_balance(*, user_id, now=None, shown=False)`. `shown=True` (only the holds the customer was told about) replaces the old `shown_available_balance`, which is gone. Spend checks never pass `shown=True`. |
| Ordinary payments never spend pocket money | `debit` refuses (`InsufficientBalance`, nothing moves) whenever the balance would fall below `pockets_total`, unless the caller passes `forced=ForcedDebit.<cause>`, whatever `respect_holds` says. Enforced in `debit` itself, not per path. |
| The shortfall rule only for named forced debits, each alerting | `ForcedDebit`: `anchor_mirror` (book purchase settle, P2P out, NIP and levy; `anchor_money_service.py`, `anchor_bank_transfer_service.py`), `anchor_correction` (late completion `_late_debit_core`, `_finish_clawback`), `reward_clawback` (`referral_tasks.py`), `refund_reversal` (reserved). `cover_shortfall(..., cause=)` writes the cause to `meta.cause`, to the ops flag detail and to `ops_alert kind=pocket_shortfall cause=... user=...`. |
| Tests | `test_unforced_debit_into_pockets_is_refused_and_nothing_moves`; `test_every_wallet_debit_is_a_checked_spend_or_names_its_forced_cause` (a source sweep: a new `debit` caller with neither fails); `test_every_purchase_debits_through_the_bill_service` (gift cards, betting and ePIN have no debit of their own). Shortfall tests now pass `forced` and assert the cause. |
| Opus lock-order review | No deadlock: every pocket lock sits under the owner's wallet row lock; holds never lock pockets; P2P locks wallets by sorted id; the Redis lock is a try-lock taken before any row lock; the readers lock nothing. Two theoretical items fixed: `update` now locks the wallet before the pocket; `close_empty_pockets` (P4) locks pockets in the `cover_shortfall` order. |
### P3 decisions
- **Every `available_balance` the app gets is the shown figure** (`available_balance(shown=True)`): a silent hold never appears in `GET /wallet` or any pocket answer, and `amount_on_hold` counts only notified holds (6b's rule, kept).
- **GET routes stay 200 when the flag is off**, with `enabled: false` and `can_create: false`, instead of 403. The app can still list pockets and move money back. `pockets_enabled` on the wallet is false for Paystack wallets and while the flag is off.
- **PIN:** the existing `X-Pin-Token` header (from `POST /auth/pin/verify`), not a PIN in the body as the plan sketched. The withdrawal has no PIN (decision P3).
- **Idempotency:** create uses the Redis `IdempotencyService` (the response is replayed). Deposits and withdrawals use the per user unique key on the entries (the move is replayed from the ledger).
- **Version gate** (`require_supported_app`, 426) on create, deposit, withdrawal and delete, the routes that change money or create state.
- **Amounts** are accepted as strings or JSON numbers; a float is read through `str`, so `1000.5` is the decimal the app sent. More than 2 decimals is refused.

### P4 decisions
- **One constant, `POCKET_TX_TYPES`** (`app/db/models/_enums.py`), used by every exclusion. Paths that are allow lists already left pocket types out and only gained tests: the spend summary (`IN_TYPES`, `OUT_TYPES`), transfer reports (`_REPORTABLE`, so a report on a pocket row is the existing 404) and the limits (`COUNTED_TYPES`, P1).
- **The label is set by the backend for pocket rows only** (`pocket_service.history_label`). It is built from the row's `meta.pocket_name`, so it keeps the name the pocket had when the money moved. Other types keep the app's own titles; adding labels for them was not in scope.
- **Statements: deny list, not allow list.** The statement lists every type except `migration` and the pocket types, as before plus two.
- **Deletion** relies on the existing rule that a non zero balance refuses deletion. With pockets inside the balance, every pocket is empty there. A pocket that somehow still holds money is left open and logged (`pocket_not_empty_at_deletion`), never hidden. Cancelling a deletion does not reopen the pockets; they were empty.
- **Cashback** (#140, #144, not on develop yet) is keyed to purchase types, so pocket rows cannot earn it. Its owner should keep pocket types out of any future allow list.
- **Not built:** the plan's alert-only AML rule for many pocket moves in an hour. AML rules (Task 7) do not exist yet; it belongs there.

### P5 decisions
- **A new router** (`admin_pockets.py`) rather than growing `admin.py` or 6b's `admin_tx_controls.py`, which another stream owns.
- **No spendable figure in the admin view.** A spendable figure subtracts every wallet hold, and support (who has `users.view`) is not shown holds in 6b's timeline. Showing it would let support infer a silent hold. The view gives `balance`, `pockets_total` and the ledger flags.
- **Alerts name ids only**, through AML's existing `ops_alert` (an ERROR log plus a best-effort ops email). Its contract is "ids and counts only, never amounts tied to a person", so the alert carries no kobo. The amounts are in the admin view. One alert per run, naming at most 20 mismatches; each mismatch also gets its own `pocket_ledger_mismatch` log line with ids.
- **Read only.** The check never corrects anything: a drift means a bug, and a person must find its cause first.
- The check's SQL (signed sum by entry kind, outer joins) is proven on Postgres as well as SQLite.

## What's involved
| Area | Path |
|---|---|
| Models | `app/db/models/savings_pocket.py`, `app/db/models/savings_pocket_entry.py` (trigger SQL), `app/db/models/wallet.py` (`pockets_total`), `app/db/models/_enums.py` (`pocket_deposit`, `pocket_withdrawal`, `PocketColour`, `POCKET_COLOUR_HEX`, `PocketStatus`, `PocketEntryKind`), `app/db/models/__init__.py` |
| Migration | `alembic/versions/202612220001_savings_pockets.py` |
| Flag | `POCKETS_ENABLED` in `app/core/config.py` |
| Settings | `app/services/app_setting_admin_service.py` (`EDITABLE_SETTINGS`), `app/services/setting_bounds.py` (`read_bounded_int`, `PocketLimits`, `POCKET_DEFAULTS`, `read_pocket_limits`) |
| Facts | `app/services/transaction_facts_service.py` (`DIRECTION_BY_TYPE`) |
| Tests (P1) | `tests/db/test_savings_pocket_model.py`, `tests/pg/test_pocket_entries_append_only.py` |
| Service (P2) | `app/services/pocket_service.py`; `app/services/wallet_service.py` (`available_balance`, `available_balance(shown=True)`, the `debit` hook); `app/services/anchor_money_service.py` (`in_flight_outbound_total`, `spendable_now`, purchase and P2P checks); `app/services/anchor_bank_transfer_service.py` (bank check); `app/services/ops_alerts.py` (`pocket_shortfall`, `pocket_ledger_drift`); `app/services/notification_service.py` (`pocket_shortfall` push); `app/api/v1/endpoints/bills.py` (electricity pre-flight) |
| API (P3) | `app/api/v1/endpoints/pockets.py`, `app/schemas/pockets.py`, `app/api/v1/api.py`, `app/api/v1/endpoints/wallet.py` + `app/schemas/wallet.py` (`pockets_total`, `pockets_enabled`, shown `available_balance`) |
| Tests (P3) | `tests/api/test_pockets.py`, `tests/api/test_min_app_version.py` (money routes) |
| FE guide (P3) | `docs/fe-integration-guide-pockets.md`, `docs/fe-integration-captures/pockets-local/` |
| Integrations (P4) | `app/db/models/_enums.py` (`POCKET_TX_TYPES`), `app/services/statement_service.py`, `app/services/admin_service.py` (dashboard), `app/services/account_deletion_service.py`, `app/services/pocket_service.py` (`history_label`), `app/api/v1/endpoints/transactions.py` + `app/schemas/transaction.py` (`label`) |
| Tests (P4) | `tests/services/test_pocket_integrations.py`, `tests/api/test_pockets.py` (`test_history_labels_saved_to_and_moved_from`); captures `docs/fe-integration-captures/pockets-local/captures-history/` |
| Admin and nightly (P5) | `app/api/v1/endpoints/admin_pockets.py`, `app/api/v1/api.py`; `app/services/pocket_ledger_check.py` (`find_mismatches`); `app/workers/tasks/pocket_tasks.py`; `app/workers/celery_app.py` (include, beat entry) |
| Tests (P5) | `tests/api/test_admin_pockets.py`, `tests/api/test_admin_permissions.py` (`GOLDEN` route pin), `tests/services/test_pocket_ledger_check.py`, `tests/workers/test_pocket_tasks.py`, `tests/pg/test_pocket_ledger_check_pg.py`; captures `docs/fe-integration-captures/pockets-local/captures-admin/` |
| Tests (P2) | `tests/services/test_pocket_service.py`, `tests/services/test_available_balance_paths.py` (each outbound path plus a source sweep), `tests/pg/test_pocket_concurrency.py` |

### Schema
| Table | Columns | Constraints |
|---|---|---|
| `savings_pockets` | `id`, `user_id`, `name` (2 to 30), `target_amount`, `colour`, `balance`, `status`, `goal_reached_at`, `closed_at`, `created_at`, `updated_at` | balance ≥ 0; 0 < target ≤ ₦100,000,000; name length; colour and status lists; index `(user_id, status)` |
| `savings_pocket_entries` | `id`, `pocket_id`, `user_id`, `kind`, `amount`, `pocket_balance_after`, `transaction_id`, `idempotency_key`, `created_at` | amount > 0; balance after ≥ 0; kind list; unique `(user_id, idempotency_key)`; index `(pocket_id, created_at)`; no update or delete |
| `wallets` | `+ pockets_total` (default 0) | ≥ 0 |

## Verification
- `tests/db/test_savings_pocket_model.py`: defaults; `test_pocket_balance_non_negative`; every CHECK refuses a bad row; `pockets_total` default and non negative, and allowed above `balance` at the database; entry checks; idempotency key unique per user only; the five colours and hex values; `test_pocket_types_not_counted_for_limits` (not in `COUNTED_TYPES`, a successful pocket row adds nothing to `spent_today`); flag off by default; settings registered with bounds and validated; reader defaults, stored values and fallback on garbage.
- `tests/pg/test_pocket_entries_append_only.py` (`test_entries_append_only`): UPDATE and DELETE refused on Postgres, also from a fresh connection.
- Migration on a scratch Postgres 15: one head (`202612220001`), upgrade, downgrade, upgrade; `\d savings_pocket_entries` shows the trigger and constraints. Container removed after.
- Touched test files plus `tests/db`, `tests/api/test_admin_settings.py`, `tests/services/test_outbound_limits_from_settings.py` and `tests/services/test_transaction_facts_service.py` pass locally; `ruff check app tests` clean. CI runs the full suite.

- P2: the pocket service, balance path and Postgres race tests, plus the Anchor money (purchase, P2P, bank), wallet hold and bill service test files: 241 passed locally. The race test proves a send and a deposit under the shared lock never both succeed, and the invariant holds in any order without it. `ruff check app tests` clean.

- P3: `tests/api/test_pockets.py` (29 tests), the version gate and wallet API tests: 104 passed locally. A live journey against the local app on Postgres 15 and Redis 7, with the flag on and off on two servers, captured 46 requests (`capture_pockets.py`). Each returned the expected status.

- P4 passes all six plan tests (`test_statement_excludes_pocket_rows`, `test_spent_this_week_excludes_pocket_rows`, `test_report_issue_refused_on_pocket_row`, `test_history_labels_saved_to_and_moved_from`, `test_deletion_closes_empty_pockets`, `test_facts_row_internal_direction`), plus the statement months, admin dashboard and label copy tests. The neighbouring statement, spend summary, transactions, transfer report, deletion and admin overview test files also pass locally: 160 passed in all. The one failure, `test_spend_summary.py::test_only_my_own_transactions`, also fails without P4. It depends on test order: `login_caller` hard codes account `9000000001`, which `make_user`'s counter also produces when that file runs alone; it passes in the full suite. A live History and statement capture was run (`capture_history.py`).

- P5 passes the three plan tests (`test_admin_pockets_needs_users_view`, `test_admin_pockets_read_audited`, `test_nightly_check_alerts_on_mismatch_ids_only`), plus tests for a drifted ledger, a 404 that is not audited, a user without pockets, the beat entry and the Postgres SQL. Together with the admin permissions, audit log and holds files, 163 passed locally. In a live admin capture, support and compliance got 200, finance 403 and an unknown user 404; the audit table then held exactly the two reads.

## Operate / roll back
- Nothing to operate yet: the flag is off and no code path uses the tables.
- **A `pocket_ledger_mismatch` alert** names the check and the ids. Open `GET /admin/users/{user_id}/pockets` for each user it names; the flags there show which invariant broke. Correct only after the cause is found. Entries are append only, so a fix is a new entry or an adjustment of `balance` or `pockets_total` in an audited migration script, never an edit of an entry.
- Roll back: revert the PR and run `alembic downgrade 202612200003`. The downgrade **refuses while any pocket holds money** (plan 9: empty and close every pocket first). The two `tx_type_enum` values stay (Postgres cannot drop an enum value); nothing references them once the code is reverted.

## Follow-ups
- P2 is built on AML 6b (#145, merged into this branch up to `fdb003b`); its migration chains off 6b's `202612200004`. Merge #145 and #148 first. If cashback merges first, re-point `down_revision`.
- 6b's `unmirrored_outbound` (hold placement) counts the NIP fee twice, so a hold can be refused by the fee amount; one shared helper with `in_flight_outbound_total` would fix it (lead to route to 6b's owner).
- Pre-existing, not ours: `ops_alerts.flag_tx_for_ops` logs with `{}` placeholders, which the `%s` style logger does not fill.
- The pocket shortfall notice has push copy only (no email template), by design.
- Pre-existing test flake, not ours: `tests/api/test_spend_summary.py::test_only_my_own_transactions` fails when run alone, because two fixtures can create the same Anchor account number.
- The plan's alert-only AML rule on pocket bursts waits for AML Task 7 (rules).
