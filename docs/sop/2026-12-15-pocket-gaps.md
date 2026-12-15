# SOP: Pockets gaps closed (ready push, shortfall against locks, break limit, deletion copy)

> Backend PR to `develop`, branch `feature/pocket-gaps-backend`; app PR to `main`, branch `feature/pocket-gaps-app`. Adebayo, 2026-12-15: "can we close every gap ... without all this back and forth", so each call below was made by the builder and is stated here. Extends `docs/sop/2026-12-15-pocket-free-lock.md`. FE contract: `docs/fe-integration-guide-pockets.md` (sections "Free lock and target date", "Shortfall", "Deleting the account with money in a locked pocket"). Behind `POCKETS_ENABLED`.

## What shipped
| # | Gap | Result |
|---|---|---|
| 1 | No push when a break finishes or the lock day arrives | A sweep every 15 minutes (`pocket_tasks.sweep_pocket_lock_ready`, on the existing Celery beat) claims each ready moment once and pushes it |
| 2 | Target date could not be edited from the pocket screen | App sheet (app PR). Backend adds `target_date_rules` to the list so min and max come from the server |
| 3 | `cover_shortfall` ignored locks | Unlocked pockets first, then a pocket with a break running, then a locked one; newest first inside each. Plain words on the ledger row, a different push, History label "Moved from Rent, lock lifted" |
| 4 | Break, cancel, break loop | One break request per pocket per 24 hours (counted from the cancelled request): 409 `POCKET_BREAK_COOLDOWN`, and `lock.break_available_at` on the pocket |
| 5 | Account deletion with a locked pocket | 409 `POCKET_LOCKED_NOT_EMPTY` naming the pocket and what to do; a standing line on the app's delete screen |
| 6 | Other follow-ups | The free lock SOP's follow-ups are all closed (list above); master checklist ticked. Open items are in "Follow-ups" below |

## Why
The free lock shipped with six known gaps. The two money ones mattered most: a forced debit (money Anchor already moved) must never fail for lack of funds, and a lock must not be the thing that decides which pocket gives way before it has to; and a customer could ask for a break, cancel, ask again forever, sending a security push each time.

## How (calls made)
| Topic | Decision | Rejected |
|---|---|---|
| Ready push marker | `savings_pockets.lock_ready_notified_at`, one per lock, cleared by `set_lock`. The sweep takes `FOR UPDATE SKIP LOCKED` on the pocket row only, re-checks, writes the marker, commits, then queues the push (at most once: a lost push beats two) | A Celery ETA task (the Redis visibility timeout is shorter than 48 hours); a per event table (a column is enough) |
| Which moments | A finished break (`reason break`) or the lock day (`reason day`); a break that ends exactly at the lock day is one push | Two pushes for the same moment |
| Quiet rules | Empty pocket, an account on hold or deleted, and a moment more than 24 hours old are marked, not pushed (so the first run after deploy and a long worker outage never spam) | Pushing everything due |
| Category | `transaction_alerts`: the customer's preference applies. The break started notice stays `security` | `security` (cannot be switched off) |
| Cadence | Every 15 minutes (`*/15`), idempotent, does nothing with the flag off | Every minute |
| Shortfall order | rank 0 unlocked (or flag off), 1 break running, 2 locked; stable sort over the rows locked newest first, so lock order is unchanged. Clock read after the row locks | Refusing to cover (would let a forced debit break `pockets_total <= balance`) |
| "Lock lifted for that amount" | The lock is pocket level, so the lock **stays on what is left**; the ledger says the amount taken is out of the lock. A pocket drained to zero keeps its date (a later deposit is locked again, as the customer chose) | Clearing the lock on any shortfall; clearing it only when drained |
| Shortfall words | `meta.lock_lifted`, `meta.note` (plain words), History label ", lock lifted", ops detail `lock_lifted=1`, one summed push per transaction that names the pockets | Two pushes |
| Break limit | `lock_break_next_at` = cancelled request + 24 hours; checked after the "repeat while breaking is a no-op" rule; cleared by `set_lock`. Only a cancel sets it, so an honest break is never held back, and the lock day or a finished break frees money whatever it says | A count per day (more state); blocking the cancel |
| Deletion | `PocketLockedNotEmpty` (a `ValueError` subclass carrying its message) from `AccountDeletionService.request_deletion` only where `WALLET_NOT_EMPTY` was already raised, so which accounts can be deleted does not change | A new rule that blocks deletion |

## What's involved
| Area | Path |
|---|---|
| Migration | `alembic/versions/202612310001_pocket_gaps.py` (two nullable columns, no backfill) |
| Model | `app/db/models/savings_pocket.py` (`lock_ready_notified_at`, `lock_break_next_at`) |
| Sweep | `app/services/pocket_lock_sweep.py`, `app/workers/tasks/pocket_tasks.py` (`sweep_pocket_lock_ready`), beat entry in `app/workers/celery_app.py` |
| Service | `app/services/pocket_service.py` (`cover_shortfall`, `_lock_rank`, `request_break`, `cancel_break`, `set_lock`, `locked_pockets_with_money`, `locked_pocket_deletion_message`, `history_label`) |
| Rules | `app/services/pocket_lock.py` (`BREAK_COOLDOWN`, `READY_PUSH_STALE`) |
| Notices | `app/services/notification_service.py` (`pocket_lock_ready`, `pocket_shortfall_lock_lifted`) |
| API | `app/api/v1/endpoints/pockets.py` (`lock.break_available_at`, `lock_rules.break_cooldown_hours`, `target_date_rules`), `account.py` and `users.py` (`POCKET_LOCKED_NOT_EMPTY`), `app/services/account_deletion_service.py` |
| Tests | `tests/services/test_pocket_gaps.py` (30), `tests/pg/test_pocket_gaps_concurrency.py` (7, real Postgres 16), additions to `test_pocket_lock_api.py`, `test_pockets.py`, the three deletion test files |
| Captures | `docs/fe-integration-captures/pockets-gaps-local/` (23 plus `notification-logs.json`, script `capture_pocket_gaps.py`) |

New code: `POCKET_BREAK_COOLDOWN` (409), `POCKET_LOCKED_NOT_EMPTY` (409). New events: `pocket_lock_ready`, `pocket_shortfall_lock_lifted`. Customer copy has no dashes and no interest, fee or penalty words (tests).

## Verification
- Fast local checks only: ruff check clean on the changed files, tests of the touched files (231 on the final pass, incl. the Postgres races against a scratch Postgres 16), migration upgrade, downgrade, upgrade on a scratch Postgres 16 (one head `202612310001`). CI is the authority for the rest.
- Mutation check: removing the shortfall ranking and the break hold fails 9 of the new tests.
- Races on real Postgres: shortfall against a withdraw of the free pocket, against a break request, two forced debits at once, cancel against a repeat break (no new break, no new notice), two asks after a cancel, two sweeps at once (one push), a sweep and a relock.
- Opus review (read only, money path): no blocker. Applied: clock read after the row locks, deletion wording for a running break, plural wording of the shortfall push, a `skipped` count in the sweep report. Not applied: break notices from empty pockets (create, break, cancel, close, repeat) only produce notices, no money moves.
- Live run on a local app, Postgres and Redis: 23 captures. **Simulated, and marked in each capture:** the passing of time (stored times edited), the sweep (run as a function call, eager Celery, fake push client, the real dispatch, inbox and `notification_logs`), and the forced debit (a call to `WalletService.debit(forced=anchor_mirror)`). Not exercised: push delivery to a device, the beat firing on a worker, staging (it needs this PR deployed).

## Operate / roll back
- `alembic upgrade head`; no env change. The sweep needs the worker and beat that already run. First run after deploy marks any lock that ended more than 24 hours ago without pushing.
- Roll back: revert the PR and `alembic downgrade 202612300001` (drops the two columns; locks and money are untouched; at worst one extra ready push per lock later).
- Switch the sweep off: `POCKETS_ENABLED` off, or remove the beat entry.

## Follow-ups
- Staging captures of the new pieces after the backend is deployed (the local run is the only live proof so far).
- Break notices from empty pockets (create, break, cancel, close, create) are still possible; harmless (no money), the route limit is 6 per minute.
- The public `POST /account/deletion-request` path with a locked pocket is tests only.
