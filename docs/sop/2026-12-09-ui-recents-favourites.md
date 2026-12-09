# SOP: Recent Timpbills recipients and favourites (UI redesign gaps 1 and 2)

> Status: PR `feature/ui-recents-favourites` to `develop`. One new table (`favourites`, migration `202612180001`), two new route groups, no change to any money path. Ledger of the gaps: `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`. FE guide: `docs/fe-integration-guide-ui-recents-favourites.md` (captures in `docs/captures/ui-recents-favourites/`).

## What shipped
| Route | Purpose |
|---|---|
| `GET /transfers/p2p/recents?limit=10` | The signed-in user's recent Timpbills recipients, newest first, one row per person, with a masked phone, the account number and a `recipient_ref` that sends without a fresh lookup |
| `GET /favourites` | The user's saved people and bank accounts, newest first |
| `POST /favourites` | Save a `timpbills` person (by `recipient_ref`) or a `bank` account (by `beneficiary_ref`, or typed `account_number` + `bank_code` + `name`). 201 when new, 200 when already saved. Max 50 |
| `DELETE /favourites/{id}` | Remove one of the caller's favourites |

## Why
The new Send screens need a Recent card and Favourites. `p2p_sent` meta only held `recipient_name`, so the app had no way to re-send to a person without typing a phone number again. The ledger asked for an endpoint rather than new meta keys.

## How
- **Recents are derived, not stored.** `RecentRecipientsService` groups the caller's own `AnchorBookTransfer` rows (direction `transfer`, purpose `p2p`, `counterparty_user_id`) joined to their `p2p_sent` transactions in `pending`, `processing` or `success`, takes `max(created_at)` per person, and scans at most 100 people. It then drops anyone who is not reachable by the same rule as a lookup (`P2PRecipientService.reachable_users` plus `anchor_enabled_for`), so every returned ref is one the send accepts. No meta change, no backfill: history written by the existing send path is enough. Rejected: writing `recipient_phone` into the transaction meta (stores third-party data twice, never exists for old rows).
- **recipient_ref reuse.** Recents mint the same signed token a lookup does (`issue_ref`, 600 s, bound to the caller), so `POST /transfers/p2p` needs no change and still re-validates reachability at send time.
- **Favourites** live in `favourites` (`kind` string + check constraints, not a Postgres enum). A `timpbills` favourite stores only `counterparty_user_id`; the name and account number are read live through the reachability rule, so a person who can no longer receive turns into `"Timpbills user"` with null `account_number` and null `recipient_ref` and nothing identifying. A `bank` favourite stores the account as saved. Two partial unique indexes (per user + person, per user + bank + account) make POST idempotent; a parallel add loses the race inside a savepoint and returns the winner. The cap of 50 is checked under a lock on the user row.
- **Server truth over client input.** `bank_name` is never accepted from the app: it comes from our cached bank list (unknown code gives 422 `BANK_NOT_SUPPORTED`; if the list is unavailable the favourite saves with a null bank name) or from the signed `beneficiary_ref`. The first saved name wins on a repeat POST (no silent rename).
- **Privacy.** Everything filters on `user_id`; unknown, foreign and malformed ids all give the same 404. Phones are masked (`mask_phone`: `816 *** 6064`); ids, email and full phone never leave the server. A Timpbills favourite shows a masked account number (`******6064`): the Opus privacy review showed that lookup by phone, then add-favourite, would otherwise turn a phone into a full account number (lookup returns name and ref only). Recents keep the full number (the user already paid that person). Logs carry the user id and an outcome flag only. The anonymisation sweep now deletes favourites of the user, favourites pointing at them, and bank favourites holding their Timpbills (own bank) number.
- No build gate (`require_supported_app`) on `/favourites` since it moves no money; recents inherit the `/transfers` gates (rollout, build).

## What's involved
- New: `app/db/models/favourite.py`, `alembic/versions/202612180001_favourites.py`, `app/schemas/favourites.py`, `app/services/favourites_service.py`, `app/services/recent_recipients_service.py`, `app/api/v1/endpoints/favourites.py`, `scripts/capture_ui_recents_favourites.py`, `docs/captures/ui-recents-favourites/`.
- Changed: `app/api/v1/endpoints/transfers.py` (recents route), `app/schemas/transfers.py`, `app/services/p2p_recipient_service.py` (`reachable_users`), `app/utils/masking.py` (`mask_phone`), `app/api/v1/api.py`, `app/db/models/__init__.py`, `app/workers/tasks/account_tasks.py` (purge).
- Tests: `tests/api/test_recent_recipients.py`, `tests/api/test_favourites.py`, `tests/api/ui_fixtures.py` (shared fixtures for the UI-gap endpoint tests), `tests/workers/test_anonymize_deleted_accounts.py`.

## Verification
- Local: ruff on the touched files; the three test files above (48 tests) pass. Migration `202612180001` upgraded on a fresh scratch Postgres to the single head, `downgrade -1` then `upgrade head` round trip, scratch container removed. CI runs the full suite.
- Live: `scripts/capture_ui_recents_favourites.py` drove the running app (local uvicorn, scratch Postgres + Redis, fake Anchor) through 25 requests; the FE guide copies those bodies. A fresh-context Opus review checked the privacy side: no high findings; fixed the account number oracle and the orphaned bank favourite; accepted two lows (below).
- Not live: a send using a recents ref over HTTP (covered by an automated test), the rollout 503, saving a Timpbills number typed in "To bank".

## Operate / roll back
Deploy runs the migration. No flag. Roll back by reverting the PR; the migration downgrade drops `favourites` (data in it is lost, nothing else depends on it). A new column is not read by any existing code.

`202612180001` revises `202612180004` (#124). Migration chain agreed with the lead (2026-12-09): `202612170001 -> 202612200001 (#122) -> 202612200002 (#128) -> 202612180003 (#118) -> 202612180004 (#124) -> 202612180001 (#109) -> 202612180002 (#110) -> 202612180005 (#130)`, merged in that order.


## Privacy review, accepted risks
- `phone_masked` shows 7 of 11 digits (`816 *** 6064`, the shape the redesign asked for). Lookup by phone already confirms any full number, so the hidden digits add no new oracle; the lower-risk option is last four only (decision for Adebayo).
- After the anonymisation sweep a Timpbills favourite row vanishes, while before it only shows as the neutral "Timpbills user"; a favouriter can tell anonymised from merely inactive. Purging is the correct privacy call.

## Follow-ups
- "Frequently used banks" (gap 3) can reuse the bank favourites and `bank_transfer` history; not built.
- Bank favourites of a Timpbills account number (our own bank): the app must save kind `timpbills` from the resolve route; the server does not convert.

## Update: account-deletion purge follows the own bank code (2026-12-09)

The anonymisation job deletes third-party **bank** favourites that point at the deleted user's own Timpbills number. It used to match only Providus (`PROVIDUS_CODE`, removed by #117). It now matches the account's real bank, by the same rule as `app/services/own_bank.py`:
- the row's stored `bank_code` when one is stored;
- otherwise `ANCHOR_OWN_BANK_CODE` (production 9PSB `120001`, staging Providus `000023`).

The same digits at another bank are someone else's account and are kept. Change in `app/workers/tasks/account_tasks.py`. Tests in `tests/workers/test_anonymize_deleted_accounts.py` cover the configured code and a stored code that differs from the setting; both fail on the old fixed-Providus rule.

## Update: `logo_url` on favourites (2026-12-09)

Every favourite now carries `logo_url` (eighth key, always present):
- **bank** favourites get our hosted logo for `bank_code`, built at read time by `bank_logo_url` (`app/services/bank_logos.py`, from #119), or `null` when we have no file;
- **timpbills** favourites get `null` (a person, not a bank).

The URL is never stored on the row, so a logo added later shows on old favourites. Change: `_with_logo` in `app/api/v1/endpoints/favourites.py` (list and add) and `FavouriteOut.logo_url` in `app/schemas/favourites.py`.

Recents are not changed: `GET /transfers/p2p/recents` lists Timpbills people only and has no bank code.

Tests: `test_logo_url_on_bank_favourites_null_on_timpbills` and `test_bank_favourite_without_a_logo_file_is_null` in `tests/api/test_favourites.py`. Both failed before the change. Captures re-run (`docs/captures/ui-recents-favourites/`), first before the logo files shipped (all `null`), then again on 2026-12-09 after #120: GTBank `000013` and Access `000014` favourites now show real URLs, the person row `null`. FE guide regenerated. That recapture built the schema from the models (`Base.metadata.create_all`), because this branch alone cannot run `alembic upgrade` once `202612180001` revises `202612180004` (#124).
