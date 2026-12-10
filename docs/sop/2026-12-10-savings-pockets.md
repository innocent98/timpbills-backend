# SOP: Savings pockets on our own ledger (plan `2026-12-10-savings-pockets.md`)

> Status: built task by task, one PR each to `develop`; nothing merged yet. Staging only, behind `POCKETS_ENABLED` (off). Decisions P1 to P15 approved at their defaults by Adebayo (2026-12-10 09:56); in particular **P1: no interest**, nothing anywhere mentions interest.

| Task | Branch | PR | State |
|---|---|---|---|
| P1 models, migration, settings, flag | `feature/pockets-models` | (this PR) | open |
| P2 pocket service, locks, `available_balance`, shortfall | `feature/pockets-ledger` | | waits for AML 6b (#145) |
| P3 endpoints and wallet fields | `feature/pockets-api` | | |
| P4 history, statement, spend, reports, deletion, facts | `feature/pockets-integrations` | | |
| P5 admin read and nightly check | `feature/pockets-admin` | | |

## What shipped

### P1: models, migration, settings, flag
- Tables `savings_pockets` and `savings_pocket_entries`, column `wallets.pockets_total`, transaction types `pocket_deposit` and `pocket_withdrawal`.
- The env flag `POCKETS_ENABLED` (default off) and three bounded app settings: `pockets_max_open` (10), `pocket_min_deposit` (₦100), `pocket_min_target` (₦1,000).
- No service, route or behaviour change yet: nothing reads or writes the new tables until P2 and P3.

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

## What's involved
| Area | Path |
|---|---|
| Models | `app/db/models/savings_pocket.py`, `app/db/models/savings_pocket_entry.py` (trigger SQL), `app/db/models/wallet.py` (`pockets_total`), `app/db/models/_enums.py` (`pocket_deposit`, `pocket_withdrawal`, `PocketColour`, `POCKET_COLOUR_HEX`, `PocketStatus`, `PocketEntryKind`), `app/db/models/__init__.py` |
| Migration | `alembic/versions/202612220001_savings_pockets.py` |
| Flag | `POCKETS_ENABLED` in `app/core/config.py` |
| Settings | `app/services/app_setting_admin_service.py` (`EDITABLE_SETTINGS`), `app/services/setting_bounds.py` (`read_bounded_int`, `PocketLimits`, `POCKET_DEFAULTS`, `read_pocket_limits`) |
| Facts | `app/services/transaction_facts_service.py` (`DIRECTION_BY_TYPE`) |
| Tests | `tests/db/test_savings_pocket_model.py`, `tests/pg/test_pocket_entries_append_only.py` |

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

## Operate / roll back
- Nothing to operate yet: the flag is off and no code path uses the tables.
- Roll back: revert the PR and run `alembic downgrade 202612200003`. The downgrade **refuses while any pocket holds money** (plan 9: empty and close every pocket first). The two `tx_type_enum` values stay (Postgres cannot drop an enum value); nothing references them once the code is reverted.

## Follow-ups
- P2 needs AML Task 6b (`available_balance`, `wallet_holds`; PR #145) merged first; it then subtracts `pockets_total` in that helper.
- If 6b or cashback merges before this PR, re-point `down_revision` to the new develop head.
