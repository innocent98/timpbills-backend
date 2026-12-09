# anchor_accounts: account number index and one row per bank and number

**What shipped:** migration `202612180003` adds a lookup index on `anchor_accounts.account_number` and two partial unique indexes so that no two rows hold the same account number at the same bank. Branch `fix/anchor-accounts-bank-number-unique` (PR to `develop`). Follow-up to the own-bank-code fix (#117), requested by the lead.

## Why

Since #117, every bank resolve and every NIP send asks "is this typed (bank code, account number) one of our accounts?" (`app/services/own_bank.py`). Before this migration:
- `account_number` had no index, so each of those checks scanned the table;
- nothing stopped two rows holding the same account at the same bank, which would make the recipient ambiguous (`.first()` picks one).

## How

| Index | Columns | Where | Purpose |
|---|---|---|---|
| `ix_anchor_accounts_account_number` | `account_number` | all rows | lookup (resolve, NIP guard, P2P by number) |
| `uq_anchor_accounts_bank_code_account_number` | `bank_code, account_number` | both set | one row per account at a bank |
| `uq_anchor_accounts_account_number_no_bank` | `account_number` | number set, no stored bank | a row with no stored bank is taken to be at the configured bank (#117), so two such rows cannot share a number |

- **Partial**, because Postgres treats NULLs as distinct and pending accounts have no number yet. This is the same pattern as `uq_anchor_nip_transfers_anchor_transfer_id`. Declared on the model with `postgresql_where` and `sqlite_where`, so the SQLite tests enforce it too.
- The same number at two different banks is allowed: those are two different accounts.
- **Duplicate guard.** Before creating the unique indexes, the upgrade counts duplicates. If there are any, it stops with the counts only (never an account number) and changes nothing, so a deploy cannot half-apply. Indexes are created inside the normal migration transaction, not `CONCURRENTLY`; the table is small (one row per user).
- A limit not enforced here: a row with no stored bank and a row with a stored code that equals the configured bank, holding the same number. The configured code lives in env, not the database. Rows get their code at activation (`anchor_account_service.py`, `acct.bank_code = active.bank_code`), so new rows always have one.
- If Anchor ever returned the same number at the same bank for a second user, activation now fails at commit (an integrity error) instead of creating an ambiguous account. The task errors and retries; that is an incident to raise with Anchor.

## What's involved

| File | Change |
|---|---|
| `alembic/versions/202612180003_anchor_account_number_unique.py` | migration with the duplicate guard |
| `app/db/models/anchor_account.py` | `__table_args__` with the three indexes |
| `tests/db/test_anchor_account_number_unique.py` | same bank refused, other bank allowed, two no-bank rows refused, rows without a number free |
| `tests/api/limits_fixtures.py`, `tests/api/statement_fixtures.py` (+ its PDF assertion), `tests/scripts/test_migrate_wallets_script.py`, `tests/scripts/test_send_anchor_notices.py`, `tests/services/test_account_deletion_anchor.py` | fixtures gave every user the same hard-coded account number; now unique placeholders per user (CI caught 14 tests). No production path writes duplicates |

## Verification

- TDD: two of the four tests fail on `develop`'s model and pass with the indexes.
- Scratch Postgres 16:
  - `alembic heads` is one head (`202612180003`);
  - `upgrade head` gives the three indexes, checked in `pg_indexes`; `downgrade -1` removes them all; `upgrade head` again is clean;
  - guard, live: two rows with the same bank and number make the upgrade stop with `(same bank: 1, no stored bank: 0) ... nothing was changed`, and the revision and indexes are unchanged.
  - The container was removed.
- Bounded local tests: P2P recipient, bank send, bank lookup, bank account endpoints and account service, 200 passed. Full suite on CI.

## Operate / roll back

- The migration id is in the 1800xx range; `down_revision` is `202612200002` (AML #128): pre-chained so the migration PRs merge back to back. Migration chain agreed with the lead (2026-12-09): `202612170001 -> 202612200001 (#122) -> 202612200002 (#128) -> 202612180003 (#118) -> 202612180004 (#124) -> 202612180001 (#109) -> 202612180002 (#110) -> 202612180005 (#130)`, merged in that order.
- If the guard stops a deploy, the counts say which kind of duplicate exists. Find the rows with a `GROUP BY ... HAVING count(*) > 1` query on the server, resolve them with Anchor's records, and rerun.
- Roll back with `alembic downgrade -1` (drops the three indexes, no data change).

## Follow-ups

- None for this change. The live-confirmation follow-ups for the 9PSB code are on the #117 SOP.
