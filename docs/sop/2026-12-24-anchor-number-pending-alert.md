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
- `app/workers/tasks/ops_tasks.py`: comma separated recipients.
- `.env.staging.enc`, `.env.production.enc`: `OPS_ALERT_EMAIL`.
- `tests/workers/test_anchor_number_pending_alert.py` (7 tests), `tests/workers/test_ops_tasks.py` (2 new).
- No migration, no setting, no API or app change, so no FE guide change.

## Verification
- Touched tests: the new file plus `test_anchor_tasks.py`, `test_anchor_sweep.py`, `test_anchor_book_sweep.py` (27 passed, with `test_ops_tasks.py`). `ruff check` and `ruff format --check` clean. `mypy` not run locally (the local environment is Python 3.14 and a dependency does not parse); CI runs it.
- Not verified live: the log line has not been seen on the server yet.

## Operate / roll back
**Ops mailbox now set (2026-12-24, Adebayo's word):** `OPS_ALERT_EMAIL=timpbills001@gmail.com,adevictor98@gmail.com` is added to `.env.staging.enc` and `.env.production.enc` (decrypt, one line added, re-encrypt; verified; no other variable changed). Staging takes it on the next `develop` deploy. **Production takes it only with the next release (develop to main), which needs Adebayo's word.** Until then production has no channel (checked on the server: `OPS_ALERT_EMAIL` and `SENTRY_DSN` both NOT set), and the ERROR line stays in the worker log only.

`send_ops_email` now accepts several addresses separated by commas and sends one mail to each (the mail client wraps a single address, so a comma list would have been one invalid address). One failing address does not block the others. Setting the address also switches on the other ops emails (AML, freeze, card, business payment alerts), which were silent.

`SENTRY_DSN` is NOT set and was left alone: it needs a Sentry project (a DSN from Adebayo's Sentry account), and our loguru ERROR lines do not reach Sentry by themselves in the current wiring (not verified).

## What the live case showed
Anchor's webhook events for the account (2026-12-24 `webhook_events`): `account.opened` and `account.initiated` at 2026-12-22 13:12:01 UTC, and no `accountNumber.created` ever. The account was opened by hand by Anchor after the SAVINGS product was enabled (we had asked for it), not by our API call. A hand-made account probably skips the automatic number step. The first account made by our own API call is the real test of automatic issuance (not yet seen live).

## Follow-ups
- Production gets `OPS_ALERT_EMAIL` at the next release. Decide on Sentry (`SENTRY_DSN`); loguru ERROR lines do not reach Sentry by themselves in our wiring (not verified).
- Anchor has to issue the number for the staff account (open question sent to Anchor 2026-12-24).
- Correction (2026-12-24): we DO handle `accountNumber.created` (`handle_account_number_created` in `app/services/anchor_events.py`): it queues an immediate advance of the matching account, found by its deposit account id. That is only a speed-up; the 2 minute sweep polls anyway, so a missing or unrecognised event can never block an account. The handler has never fired live (Anchor has sent no such event yet), and it guesses where the account id sits in the payload (`settlementAccount` or `account`), so capture a real one and check it.
- Anchor's docs describe 9PSB numbers through a separate `ReservedAccount` resource (`POST /pay/reserved-account`, `provider` `ninepsb`, production only). We use deposit account numbers; ask Anchor which one live 9PSB accounts are meant to use.

## Update 2026-12-25: numbers do arrive automatically
A second user's account opened by our code got its account number 4 seconds after the deposit account was created, with no dashboard action. The 22 Dec case (no number) was an account Anchor staff made by hand. The alert stays as a safety net.

