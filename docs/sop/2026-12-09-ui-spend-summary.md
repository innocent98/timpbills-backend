# SOP: Spend summary and transaction category (UI redesign gaps 6 and 5)

> Status: PR `feature/ui-spend-summary` to `develop`. One nullable column (`transactions.category`, migration `202612180002`), one new route, `category` added to two existing request bodies and to the transaction views. No change to any money path. FE guide: `docs/fe-integration-guide-ui-spend-summary.md` (captures in `docs/captures/ui-spend-summary/`).

## What shipped
| Change | Purpose |
|---|---|
| `GET /transactions/summary?from&to&group` | Money in, money out, per-day and per-category totals over whole Africa/Lagos days (1 to 93), computed over the user's whole ledger for Home "Spent this week" and the Transactions month strip |
| `transactions.category` + optional `category` on `POST /transfers/p2p` and `POST /transfers/bank` | The category chip chosen on Send, stored on the transfer |
| `category` on `/transactions` rows and detail | transfers: the saved pick; bills and ePIN: `bills`; gift cards: `shopping`; else null |

## Why
The phone summed the first page of `/transactions` (20 to 100 rows), which is wrong for any heavy user, and the handoff's category chips and "Spent this week" details had nowhere to read a category from.

## How
- **One bounded read, aggregated in Python.** `SpendSummaryService` selects five columns for the user's rows in the range (index `ix_tx_user_created`) and sums by type, status, Lagos day and bucket. The range is capped at 93 days, so a heavy user reads at worst a few thousand rows. Rejected: SQL `GROUP BY` on a timezone-shifted date (`timezone()` on Postgres, `datetime(...,'+1 hour')` on the SQLite the tests use) because the two dialects would diverge and the tests would not cover the production expression. Africa/Lagos is UTC+1 with no DST, but the code uses `zoneinfo` so it does not assume that.
- **What counts** is one table in `app/services/spend_categories.py` (`IN_TYPES`, `OUT_TYPES`, statuses). In: settled funding, received transfers, rewards. Out: pending, processing, success and `refund_failed`. `failed`, `refunded`, `refund_pending` originals, `refund` rows and `migration` never count: an auto-refunded purchase leaves a `failed` original plus a `refund` row, a manual admin refund walks the original to `refunded`; dropping both sides nets to zero either way (see `reference_refund_data_model`). Amounts use `amount` only: bills store the total including the fee in `amount`, and bank transfer fees are their own `transfer_fee` rows.
- **Category by type, stored only for transfers.** Bills and gift cards are categorised when read (no backfill, one place to change). Transfers carry `Transaction.category`; unknown stays null on the row and is `other` in the summary. Fees and levies are a summary-only `fees` bucket so the chart sums to `money_out`.
- **category is metadata, set after the send.** `_set_category` runs once the send has produced its transaction, in its own commit; a failure logs and never affects the money or the response. It is outside the idempotency hash (a replay returns the first result and keeps the first category). The send response shape is unchanged.
- `/transactions/summary` is declared before `/transactions/{reference}` so the path is not read as a reference.

## What's involved
- New: `app/services/spend_categories.py`, `app/services/spend_summary_service.py`, `alembic/versions/202612180002_transaction_category.py`, `scripts/capture_ui_spend_summary.py`, `docs/captures/ui-spend-summary/`.
- Changed: `app/db/models/transaction.py`, `app/api/v1/endpoints/transactions.py`, `app/api/v1/endpoints/transfers.py` (`_set_category`), `app/schemas/transaction.py`, `app/schemas/transfers.py`, `app/schemas/bank_transfers.py`.
- Tests: `tests/api/test_spend_summary.py`, `tests/api/test_transfer_category_p2p.py`, `tests/api/test_transfer_category_bank.py`, `tests/api/summary_fixtures.py`.

## Verification
- Local: ruff on the touched files; the three new test files plus `test_p2p_send.py`, `test_bank_send.py` and `test_transactions_list.py` pass. Migration `202612180002` on a fresh scratch Postgres (single head), upgrade, downgrade -1, upgrade round trip; scratch containers removed.
- Live: `scripts/capture_ui_spend_summary.py` ran the real app (local uvicorn, scratch Postgres and Redis, fake Anchor) through 12 requests; day, week and month numbers were checked by hand against the seed (Tuesday 31560.00 = 30000 + 1500 + 10 + 50, etc.).
- Not live: sending with `category` over HTTP (automated tests drive the real endpoints), betting, flight, ePIN and clawback rows in the summary.

## Operate / roll back
Deploy runs the migration (nullable column, instant). No flag. Roll back by reverting; `downgrade` drops the column (the saved categories are lost, nothing else reads them).

## Follow-ups
- The frequent-spend "details" screen may want per-category counts; add `count` per bucket when asked.
- Category is not editable after the send; a `PATCH /transactions/{ref}/category` would be small if the receipt screen needs it.

## Migration chain
`202612180002` revises `202612180001` (#109; this branch carries #109's commits). Chain agreed with the lead (2026-12-09): `202612170001 -> 202612200001 (#122) -> 202612200002 (#128) -> 202612180003 (#118) -> 202612180004 (#124) -> 202612180001 (#109) -> 202612180002 (#110) -> 202612180005 (#130)`, merged in that order.
