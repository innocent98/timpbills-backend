# SOP: Pockets free lock (target date, opt in lock, 48 hour break)

> Shipped in PR (this branch, `feature/pocket-free-lock`, to `develop`). Backend only; the app screens come in their own PR after the pockets polish PR merges. Approved by Adebayo 2026-12-15 in his words: "Yes, free lock only". Behind the existing `POCKETS_ENABLED` flag. Extends `docs/sop/2026-12-10-savings-pockets.md`. FE contract: `docs/fe-integration-guide-pockets.md`, section "Free lock and target date".

## What shipped
A pocket may carry a display only **target date**, and, separately, an opt in **lock until a date**. While locked the server refuses to move money back or delete a pocket that holds money. Breaking the lock costs **nothing but 48 hours** (cancel any time in the window; the lock then stays). After the lock day the pocket unlocks by itself. **No fee, no penalty, no share of the saved money, no interest.**

## Why
Adebayo asked whether an early withdrawal penalty (3 to 5 percent) would work. The lead advised against taking a percentage of principal on a product that earns nothing (it reads as a fine; CBN consumer protection and Anchor terms risk) and proposed a free lock with a cooling period instead. The lock is a commitment device the customer chooses, not a charge.

## How (rules and the small calls made)
| Rule | Decision |
|---|---|
| Lock day | A Lagos **calendar day** (`lock_until`, `DATE`). The money is movable **from 00:00 Lagos on that day** (`today_lagos >= lock_until` means unlocked). No time of day for the customer to misread. |
| Bounds | At least **7 days** and at most **24 calendar months** from today (Lagos). Both ends inclusive. Sent to the app as `lock_rules` so nothing is hardcoded. |
| Target date | Display only, tomorrow to 10 years. Edited by `PATCH` (`null` clears it). Never touches money. |
| Break | `POST /pockets/{id}/lock/break` sets `lock_break_effective_at = min(now + 48h, lock day 00:00 Lagos)`. A repeat while one runs changes nothing (no extending or shortening). Cancel then ask again starts a fresh 48 hours. |
| Cancel | `DELETE /pockets/{id}/lock/break`. Refused once the break has finished (the money is already movable). |
| State | Derived on read, never stored: `none` (no lock, day passed, or break finished), `locked`, `breaking`. A finished break leaves the pocket unlocked until the customer locks it again. |
| Setting a lock | Only when `none` (create, or `POST /pockets/{id}/lock`). The same date again is a safe 200 (retry after a lost reply); another date on a locked or breaking pocket is 409. |
| Deposit | Always allowed on a locked pocket. |
| Delete | Refused while locked **only if the pocket holds money**; an empty locked pocket can be deleted. |
| Shortfall | `cover_shortfall` (a forced debit restoring `pockets_total <= balance`) is **never blocked**; it is not the customer withdrawing. |
| Flag off | The lock is **not enforced** (withdraw and delete already work with the flag off so rollback strands no money). Setting a lock is 403 `FEATURE_DISABLED`; break and cancel are not gated. |
| PIN | None for lock, break or cancel: the money stays in the account and the 48 hours is the friction. The break push (security category) tells the owner if someone else broke it. |
| Error status | 409 for the lock refusals, not 423: the app's Dio interceptors treat 423 as "account restricted". |
| Copy | No dashes, no interest, fee or penalty words (test `test_copy_has_no_dashes_and_no_interest_words`). |
| Lock order | Unchanged: money lock, wallet row, pocket row. Every lock check and every lock edit runs **under the wallet then pocket row locks and reads the clock only there**, so a break, a cancel, a withdrawal, a delete and the lock day serialise on the pocket row. |
| UTC storage | Break times are stored in UTC (a SQLite run kept a zone's wall clock, found by a test). |

Rejected: a percentage penalty (above); a time of day for the lock; making `lock_until` editable on a locked pocket (would allow shortening); a Celery ETA task for a "ready" push (the Redis broker's visibility timeout is shorter than 48 hours and would redeliver).

## What's involved
| Area | Path |
|---|---|
| Migration | `alembic/versions/202612300001_pocket_free_lock.py` (down revision `202612290001`; four nullable columns plus `ck_savings_pockets_lock_break`; no backfill) |
| Model | `app/db/models/savings_pocket.py` (`target_date`, `lock_until`, `lock_break_requested_at`, `lock_break_effective_at`) |
| Rules | `app/services/pocket_lock.py` (pure: state, Lagos day math, bounds, formatting) |
| Service | `app/services/pocket_service.py` (`_refuse_if_locked` in `withdraw` and `close`; `set_lock`, `request_break`, `cancel_break`; `create` and `update` take dates; new error codes) |
| Routes | `app/api/v1/endpoints/pockets.py` (`POST /{id}/lock`, `POST /{id}/lock/break` at 6 per minute, `DELETE /{id}/lock/break`; `target_date` and `lock` on every pocket; `lock_rules` on the list), `app/schemas/pockets.py` |
| Notice | `app/services/notification_service.py` (`pocket_lock_break_started`, security category, push and inbox) |
| Admin | `app/api/v1/endpoints/admin_pockets.py` (`lock_state`, `lock_until`, `lock_break_ready_at` per pocket, for support) |
| Tests | `tests/services/test_pocket_lock.py` (60), `tests/api/test_pocket_lock_api.py` (15), `tests/pg/test_pocket_lock_concurrency.py` (7, real Postgres), `tests/api/test_admin_pockets.py`, `tests/api/test_pockets.py` |
| FE guide and captures | `docs/fe-integration-guide-pockets.md`, `docs/fe-integration-captures/pockets-lock-local/` (42 captures), older pockets captures re-run |

New codes: `POCKET_LOCKED`, `POCKET_LOCK_BREAKING`, `POCKET_LOCK_DATE_INVALID`, `POCKET_LOCK_TOO_SOON`, `POCKET_LOCK_TOO_FAR`, `POCKET_TARGET_DATE_INVALID`, `POCKET_ALREADY_LOCKED`, `POCKET_NOT_LOCKED`, `POCKET_BREAK_NOT_PENDING`.

## Verification
- Unit and API: the pocket service, lock, API, admin, model and notification gating test files pass locally (187 then 114 on the final pass).
- Races on real Postgres 16 (`tests/pg/test_pocket_lock_concurrency.py`): break and withdraw, double break (one break, one notice), withdraw and delete on the exact lock day (money moves once), the second before the lock day, cancel and withdraw at and just before the ready instant, lock and withdraw. Repeated three times.
- **Mutation check:** with the two `_refuse_if_locked` calls removed, 9 of the lock tests fail.
- Opus review (read only): no blocker. Applied: break notice moved to the security category, break route limited to 6 per minute, the check constraint now also requires `effective >= requested`. Not applied, see follow-ups.
- Migration on a scratch Postgres 16: one head (`202612300001`), upgrade, downgrade, upgrade; `\d savings_pockets` shows the columns and constraint.
- Live journey: 42 captures against the local app on Postgres and Redis with the flag on and off. Two of them move the clock by editing stored times (marked in the guide).
- Python 3.11: the changed files compile on 3.11; CI is the authority.
- Staging (2026-12-15, backend `0cad1f7`, Anchor sandbox): 34 live captures in `docs/fe-integration-captures/pockets-lock-staging/` (HTTP only; the 48 hour break finishing, the lock day and the flag off are not reachable there, so they stay local only). One small locked pocket (100 naira sandbox) is left on the test user. The app PR (`innocent98/timpbills#17`) was driven on a simulator against it.

## Operate / roll back
- Needs no env change: it rides on `POCKETS_ENABLED`. Run `alembic upgrade head`.
- Roll back: revert the PR and `alembic downgrade 202612290001`. Dropping the columns lifts every lock; no money is moved or lost.
- Support: `GET /admin/users/{id}/pockets` shows `lock_state`, `lock_until` and `lock_break_ready_at` for a customer who asks why money cannot move.

## Follow-ups
- App screens (lock toggle and date picker, countdown, break flow, the terms line, locked error handling): separate app PR after the pockets polish PR merges.
- No push when a break finishes or a lock day arrives (needs a marker column and an hourly sweep). The app shows it itself for now.
- `cover_shortfall` takes the newest pocket first and ignores locks; taking unlocked pockets first would keep locks whole (rare, forced path).
- Account deletion refuses a non zero balance, so a customer with a locked pocket must break the lock (48 hours) first; the deletion error copy may deserve a line about it.
- Break notices: a break, cancel, break loop is limited by the 6 per minute route limit only; a per pocket notice window would stop it entirely.
