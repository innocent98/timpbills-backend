# Alert when an Anchor account waits too long for its account number

**Shipped:** branch `fix/anchor-number-pending-alert` (2026-12-24), PR to `develop`.

## Why
On 2026-12-24 the first live account (Adebayo's) sat in `number_pending` with no error. Anchor showed the SAVINGS deposit account as `ACTIVE` (created 2026-12-22), but `GET /api/v1/account-numbers?AccountId=` returned an empty list and the account's own `accountNumber` field is masked (`******` plus 4 digits). Nothing in our app flagged it: the number step keeps asking every 2 minutes, records no error when the list is simply empty, and `updated_at` moves with every lease so it cannot tell how long a row has waited. It only came to light because the owner noticed.

Anchor's docs (read 2026-12-24, `docs/account-numbers`, `docs/creating-deposit-account-resource`) say the number is generated automatically after the account is created and announced by the `accountNumber.created` webhook; no call to create one is documented. Our read call matches the documented list call. So the blocker was on Anchor's side, and the gap on ours was visibility.

## How
`alert_number_pending_impl` (in `app/workers/tasks/anchor_tasks.py`) runs at the end of each 2 minute `sweep_anchor_accounts`. For every live user whose row is `number_pending` with a deposit account, it remembers the first sighting in Redis (`anchor:number_pending_since:<row id>`, 7 days) and, once the row has waited 1 hour or more, logs ERROR `anchor_number_stuck user_id=... waiting_minutes=...` and queues an ops email (`send_ops_email`: user id and minutes only), at most once an hour per row (`anchor:number_pending_alert:<row id>`).

Decisions:
- **Redis, not a new column.** The row has no "entered number_pending" time and a migration for a log line is not worth it. A Redis flush only restarts the hour.
- **Same style as `anchor_outbox_paused` and the AML ops alert:** an ERROR log line plus a best-effort ops email, once an hour, ids and minutes only (never the Anchor account id or number). A failure to queue the email is logged by type and ignored.
- **Cannot hurt the sweep:** the alert runs after the sweep and any failure is logged, not raised.
- Rejected: using the masked `accountNumber` on the account record (cut off, may not be payable), and nudging the row by SQL (nothing to reset; Anchor has not issued a number).

## What's involved
- `app/workers/tasks/anchor_tasks.py`: `alert_number_pending_impl`, `_alert_number_pending_then_close`, call at the end of `sweep_anchor_accounts`.
- `tests/workers/test_anchor_number_pending_alert.py` (7 tests).
- No migration, no setting, no API or app change, so no FE guide change.

## Verification
- Touched tests: the new file plus `test_anchor_tasks.py`, `test_anchor_sweep.py`, `test_anchor_book_sweep.py` (27 passed, with `test_ops_tasks.py`). `ruff check` and `ruff format --check` clean. `mypy` not run locally (the local environment is Python 3.14 and a dependency does not parse); CI runs it.
- Not verified live: the log line has not been seen on the server yet.

## Operate / roll back
**Production has neither channel on today** (checked 2026-12-24: `OPS_ALERT_EMAIL` NOT set, `SENTRY_DSN` NOT set), so until `OPS_ALERT_EMAIL` is set in the production env file nobody is told: the ERROR line stays in the worker log only. Setting it (Adebayo's) also switches on the other ops emails (AML, freeze, card, business payment alerts).

After deploy: `docker logs timpbills_worker --since 2h 2>&1 | grep anchor_number_stuck`. Roll back by reverting the PR; nothing is stored apart from two expiring Redis keys per row.

## What the live case showed
Anchor's webhook events for the account (2026-12-24 `webhook_events`): `account.opened` and `account.initiated` at 2026-12-22 13:12:01 UTC, and no `accountNumber.created` ever. The account was opened by hand by Anchor after the SAVINGS product was enabled (we had asked for it), not by our API call. A hand-made account probably skips the automatic number step. The first account made by our own API call is the real test of automatic issuance (not yet seen live).

## Follow-ups
- Set `OPS_ALERT_EMAIL` in the production env (Adebayo). Decide on Sentry (`SENTRY_DSN`); loguru ERROR lines do not reach Sentry by themselves in our wiring (not verified).
- Anchor has to issue the number for the staff account (open question sent to Anchor 2026-12-24).
- We do not yet handle the `accountNumber.created` webhook; the sweep polls instead. Its payload is not documented, so capture a live one first.
- Anchor's docs describe 9PSB numbers through a separate `ReservedAccount` resource (`POST /pay/reserved-account`, `provider` `ninepsb`, production only). We use deposit account numbers; ask Anchor which one live 9PSB accounts are meant to use.
