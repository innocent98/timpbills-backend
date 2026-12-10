# SOP: Transaction facts, user devices, admin transaction search and CSV export (AML plan Task 6a, 2026-12-10)

> Status: **PR open to `develop`, not merged** (branch `feature/aml-transaction-facts`). Migration `202612200003` (off `202612190001`, develop's head). Nothing in production was touched. Production needs one step after merge: run the backfill (see "Operate").

## What shipped
Every new transaction gets a `transaction_facts` row in the same database transaction. The row holds the direction (`in`, `out`, `internal`) and the counterparty: `user:<uuid>` for another Timpbills user, or `bank:<hmac>` for a bank account (never the full number). When the customer made the transaction in the app, it also holds the app install id (`X-Device-Id`), the client ip and the app build. `user_devices` remembers which installs each user uses.

The admin transactions list can now filter by amount range, direction, counterparty, device, ip and a list of references. The detail shows the facts. A new CSV export (`tx.export`, audited) downloads the current search. A daily check alerts on transactions without facts, and a backfill script fills in older ones. These are the data that the Task 7 monitoring rules (R04, R05, R07, R09, R10, R11) and the Task 6b holds read.

## Why
The AML rules need to ask "has this user paid this account before?", "how many users share this phone?" and "how much came in from distinct senders today?". These questions need indexed data. `transactions` has only a `(user_id, created_at)` index and keeps the counterparty in free-form `meta` (audit A5). Plan section 4.2 chose a side table so the hot table is not altered.

## How
- **One choke point, not one edit per money service.** Every transaction row in the app is created by `TransactionService.create`, `create_p2p_received` or `create_refund` (`app/services/transaction_service.py`). Each one now flushes the row and stages its fact (`transaction_facts_service.write_fact`) before the caller commits, so all 20 transaction types are covered and a new money path cannot forget it. The plan listed per-service edits; this is a deliberate deviation. Only the call sites that know the other side better than `meta` does pass a counterparty:
  - P2P sent and received: the other user id (`anchor_money_service.py`);
  - both Anchor inbound paths: the sender account (`anchor_inbound_service.py`).
- **Consistency.** The fact and the transaction commit or roll back together. A database error on the fact insert fails the money move, which is the plan's rule. Working out the counterparty is pure Python and guarded: odd `meta` gives a minimal row (direction only), so a facts bug in that code cannot block a payment.
- **Bank keys.** `bank:` plus the first 32 hex characters of HMAC-SHA256 of the account digits. The key is `AML_COUNTERPARTY_HASH_KEY`, or a key derived from `SECRET_KEY` when that is unset.
  - Why hash: the inbound services deliberately keep only the masked sender number in `meta`, and the plan forbids returning full account numbers. A keyed hash still lets the rules match the same account across rows, and lets admin search work, since the typed number is hashed and the typed value is not stored, not even in the audit row.
  - Digits only, no bank code: inbound credits give a bank *name* and outbound transfers a bank *code*, and matching on the number lines up "money in from X, money out to X". A 10-digit NUBAN can repeat across banks. That rare collision is acceptable for monitoring signals.
  - Rejected: the plan's literal `bank:<code>:<account>`, which stores full numbers (including inbound ones that were deliberately masked) and does not match in to out.
- **Device, ip, build.** `RequestContextMiddleware` (pure ASGI) binds a mutable `RequestContext` per request: `X-Device-Id` (8 to 64 of `[A-Za-z0-9_-]`, else dropped; `_` accepted since 2026-12-10, see below), the client ip (already resolved through `TRUSTED_PROXY_IPS`) and the build from `X-App-Version`. `get_current_user` writes the caller's user id onto it. A fact gets the device fields **only when the caller is the transaction's owner AND the customer started the row** (money out, or a card top up: wallet funding with no `funding_channel`). So the recipient row of a P2P, created inside the sender's request, never carries the sender's phone, and a refund or bank credit applied during the owner's status poll does not look as if their phone started it. Webhooks and Celery rows get nulls. The ip is stored in canonical form (IPv4-mapped IPv6 becomes IPv4). The build is dropped unless it fits a Postgres int4, so a client-chosen `X-App-Version` cannot fail a money row (Opus review finding).
- **`user_devices`.** `get_current_user` upserts `(user, device)` at most once an hour per pair, using an in-process cache plus the unique key. A user keeps at most 20 device rows (`MAX_DEVICES_PER_USER`), because `X-Device-Id` is client chosen and a user rotating it must not grow the table or skew the device-sharing signal. Like the build tracker, this is best effort and never fails a request. We record it there rather than at token mint, because the mint points commit nothing (tokens live in Redis). Every signed-in session passes through `get_current_user` anyway.
- **Who sees device and ip.** Device id and ip are personal data. On the transaction detail they are `null` for roles without `users.view` (finance), and the device and ip filters answer 403 `FILTER_NOT_ALLOWED` for those roles. The automated security review on the first commit flagged this.
- **CSV export.** `GET /admin/transactions/export` takes the same filters and returns every match, newest first.
  - It answers 422 `EXPORT_TOO_LARGE` above 10,000 rows.
  - The file has no email, phone, device, ip or full account number for any role, and formula-leading cells get a `'`.
  - It writes an audit row `tx.export` with the filters (counterparty as its key) and the row count.
  - The central contact-mask middleware refuses non-JSON bodies for roles without `users.view`. The export therefore sets `request.state.admin_response_self_masked = True`, a server-side flag added to the middleware for exactly this case (its docstring asked for an explicit opt-out).
  - The route is declared before `/transactions/{reference}`.
- **Daily check.** `aml_tasks.check_transaction_facts` runs at 04:23 UTC. It counts transactions from the last 48 hours (older than 10 minutes) with no facts row and raises an ops alert: an ERROR log for Sentry plus an ops email, with counts only. Task 7 folds this into rule R14.
- **Backfill.** `scripts/backfill_transaction_facts.py` runs as a dry run by default; `--apply` writes. It uses keyset pages, prints counts only, and a rerun is a no-op.
  - P2P counterparties come from `anchor_book_transfers`, with a fallback through `counterparty_reference`.
  - Bank transfers are keyed from `meta.account_number`.
  - Old inbound credits keep the name and mask only, with no key.
  - Device, ip and build stay null on backfilled rows. Rows are marked `source = 'backfill'`.

## What's involved
| Area | Path |
|---|---|
| Models | `app/db/models/transaction_fact.py`, `app/db/models/user_device.py` (registered in `app/db/models/__init__.py`) |
| Migration | `alembic/versions/202612200003_transaction_facts.py` |
| Facts service | `app/services/transaction_facts_service.py` (`DIRECTION_BY_TYPE`, `bank_key`, `user_counterparty`, `bank_counterparty`, `derive_counterparty`, `build_fact`, `write_fact`, `count_missing`, `counterparty_query_key`) |
| Writes | `app/services/transaction_service.py` (create, create_p2p_received, create_refund); counterparties in `anchor_money_service.py` (P2P), `anchor_inbound_service.py` (both inbound paths) |
| Request context | `app/core/request_context.py`, `app/middleware/request_context.py`, `app/main.py`, `app/api/deps.py` (`get_current_user`) |
| Devices | `app/services/user_device_service.py` |
| Admin | `app/api/v1/endpoints/admin.py` (`tx_search_params`, list, `/transactions/export`, detail), `app/services/admin_service.py` (`TxSearch`, `_transactions_query`, `export_transactions`, detail `facts`), `app/middleware/admin_contact_mask.py` (`STATE_SELF_MASKED_KEY`) |
| Check and backfill | `app/workers/tasks/aml_tasks.py`, beat in `app/workers/celery_app.py`, `scripts/backfill_transaction_facts.py` |
| Config | `AML_COUNTERPARTY_HASH_KEY` (optional) in `app/core/config.py` |
| FE guide | `docs/fe-integration-guide-admin-security.md` section 13 and the verification table; captures `docs/fe-integration-captures/aml-admin-local/transaction-facts/` |

## Verification
- TDD. New tests:
  - `tests/services/test_transaction_facts_service.py`: direction for every type; keys; bad meta; device only on the owner's row; roll back together; the missing check;
  - `tests/services/test_user_device_service.py`;
  - `tests/scripts/test_backfill_transaction_facts.py`: dry run changes nothing; apply; rerun no-op; counts only, no PII;
  - `tests/workers/test_aml_tasks.py`;
  - `tests/api/test_admin_transactions_search.py`: every filter, bad values, detail facts, export, finance export, formula cells, 10k cap, device and ip hidden from finance, oversized build, more than 2 decimal places.
- Facts tests added to the real money-service tests: P2P (both rows), bank transfer (every row of the transfer has facts), NIP inbound and inbound payment (same key for the same sender account). `tests/api/test_wallet_fund.py` checks an API request end to end: device, ip and build on the fact, plus the `user_devices` row.
- The permission golden table and the contact-mask route walk include the export route, and a mini-app test covers the self-masked opt-out.
- Fresh-context Opus review: no critical finding. Fixed: (1) an oversized build in `X-App-Version` overflowing Postgres int4 and failing money rows; (2) device and ip filters open to finance (the automated security review had already flagged the detail; both closed); (3) per-user device cap; (4) ip normalised on write, and amount filters with more than 2 decimal places refused (a `1E-1000000` would overflow Postgres numeric); (5) device fields only on rows the customer started.
- Locally: 405 touched tests pass; `ruff check` clean on touched files; `bash scripts/security-scan.sh` has no blocking findings and none in these files. Migration round trip on a scratch Postgres 15: one head `202612200003`; upgrade, downgrade, upgrade.
- Live: the local app on scratch Postgres and Redis, 20 captures (`capture_transaction_facts.py`). psql confirmed the `user_devices` row and the `tx.export` audit rows. The backfill ran live: dry run, apply, no-op rerun (`backfill-run.txt`).
- Not live: real P2P and NIP through the Anchor sandbox. Those rows were seeded through `TransactionService` with the services' own arguments; the service tests cover them. Nothing has been run on staging.

## Operate / roll back
- **After deploy:** run `poetry run python scripts/backfill_transaction_facts.py`, read the counts, then run it with `--apply`. Until then the daily check alerts on the last 48 hours, and facts filters do not match old rows.
- **Hash key:** setting `AML_COUNTERPARTY_HASH_KEY` is optional. If you set it, do it **before** the first deploy with facts, and never change it, nor `SECRET_KEY` while the key is unset. A new key gives every bank account a new key: history comparisons break and the backfill cannot rebuild inbound keys. Rotating `SECRET_KEY` for other reasons therefore needs `AML_COUNTERPARTY_HASH_KEY` set to the old derived value first; ask before rotating.
- **App:** the mobile app should send `X-Device-Id` (plan N14, Task 12; FE guide 13.6). Until it does, `device_id` stays null and R09 stays dormant.
- **Roll back:** revert the PR and `alembic downgrade 202612190001`. The downgrade drops both tables. Counterparty facts can be rebuilt by the backfill; device and ip history cannot.

### Update 2026-12-10: device ids with `_` were dropped
- **What:** `_DEVICE_ID_RE` in `app/core/request_context.py` now accepts `_` (`^[A-Za-z0-9_-]{8,64}$`). PR on branch `fix/device-id-underscore`.
- **Why:** the app's install id uses a URL-safe alphabet that includes `_`. The old pattern dropped any id containing `_` without a log, so about 40% of installs (UI redesign session's estimate) had `device_id` null on their facts and no `user_devices` row. The biometric schema (`app/schemas/biometric.py`) already accepted `_` for the same id, so the two features disagreed.
- **Why a backend fix, not the app:** builds already in the stores send `_`. Only the server can cover them without an app release, and one id stays the same across biometric and AML. The app-side `_` to `-` mapping on `feature/ui-redesign` (`10cb0fa`) should be reverted once this is on staging.
- **Verification:** `tests/services/test_transaction_facts_service.py::test_device_id_header_is_validated` gained `_` cases (failed before the change, pass after) and a dotted id stays refused. Whole file: 40 passed.
- **Data:** facts already written with a null device stay null (the device cannot be recovered). No migration.

## Follow-ups
- Task 6b: the flagged and held filters (need `transaction_flags` and `transaction_holds`).
- Task 7: R14 reads `count_missing`; the rules read these indexes.
- Mobile Task 12: send `X-Device-Id`.
- Paystack-era DVA funding keeps only the masked sender, so those rows have no counterparty key (nothing to rebuild from).
- The facts row records the transaction's `created_at` at creation. A later status change does not touch it, by design.
