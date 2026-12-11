# SOP: Card freeze, compliance converge and closing a card (virtual cards plan Task C6, 2026-12-10)

> Status: **built on `feature/cards-freeze`, held local** (stacked on
> `feature/cards-payments`, C5, which waits with C4 for develop's head and the C2
> migration re-chain). Behind `cards_enabled` (off); freeze, unfreeze and close stay open
> with the flag off. Built against the FAKE Anchor card client. Migration `202612230002`.

## What shipped
- `POST /api/v1/cards/{id}/freeze` (no PIN) and `POST /cards/{id}/unfreeze` (PIN token):
  the user's own switch. A compliance freeze answers 423 `CARD_UNAVAILABLE` with the
  neutral text; Anchor keeping the card frozen answers 409 `UNFREEZE_REFUSED`.
- **Compliance converge** (`CardFreezeService.converge`): after every access change, a
  `restricted`, `suspended` or `closed` user's card is frozen on our side at once and at
  Anchor; reactivation lifts only our freeze. Daily reconcile retries failures and reads
  the card back at Anchor.
- **Closing a card** (`DELETE /cards/{id}`, PIN token, 202 `closing`; account closed;
  account deletion): wait for open moves, move the whole card balance back to the wallet,
  wait for held payments, cancel at Anchor, `terminated`.
- **Account deletion** refuses with 409 `CARD_NOT_EMPTY` (money on the card) or
  `CARD_BUSY` (card being made, or closing with money still on it); an empty card starts
  closing in the deletion's own commit.

## Why
Plan 4.1, 4.3 path 5, 4.5; decision C15; Review Focus 3. A restricted user must not be
able to spend card money at Anchor, a user must never be able to lift a freeze compliance
placed, and a reactivation must never lift a freeze the user placed. A closed or deleted
account must not leave money or a live card at Anchor.

## How
**Two columns, never one flag** (`app/db/models/card.py`): `user_frozen_at` and
`compliance_frozen_at`. `card_freeze_service.settled_status` derives `status` from them
(`compliance_frozen`, else `frozen`, else `active`; `terminating` is kept). Anchor is
unfrozen only when neither is set.

**User switch** (`app/services/card_freeze_service.py`): locks the card row for the whole
step, including the Anchor call. Freeze needs Anchor to answer `INACTIVE`, unfreeze needs
`ACTIVE` ("not every frozen card is eligible"); anything else changes nothing on our side.
Unfreeze also refuses (423) while the user's access state blocks money out and the
converge has not run yet (fail closed).

**Converge** (same contract as `anchor_freeze_service.converge`):
| Access state | What happens |
|---|---|
| restricted, suspended, closed | `compliance_frozen_at` set, status `compliance_frozen`; Anchor `freeze` unless the user's own freeze already holds it `INACTIVE` |
| closed | also `begin_terminate(reason=account_closed)` and a close step queued |
| active | lift only ours: Anchor `unfreeze` only when the user has not frozen it too; else stays `frozen` |
| any failure | rollback, then the card is blocked on our side anyway, `compliance_freeze_error` stored, `card_compliance_(un)freeze_failed` alert; the daily reconcile retries |

Hooks: `user_access_service` queues `sync_card_freeze` next to the Anchor account freeze
sync (all three sites: immediate actions, reactivation, approvals); `card_service` queues
it when a card activates for a user who is already restricted. Note the deposit account
freeze (AML 5b) covers suspended and closed only; the card freeze also covers restricted
(plan 4.5), because a card spends at Anchor without passing our money out checks.

**Close** (`app/services/card_terminate_service.py`): `begin_terminate` marks
`terminating`, `terminate_requested_at`, `terminate_reason`. `step`:
1. a card transfer still open: wait 2 minutes;
2. `GET /cards/:id`: available money → `CardFundingService.unfund_for_close` writes one
   `card_unfunding` row for all of it through the C4 outbox (inside the user's money lock;
   credited once on `COMPLETED`, `OverCapPolicy.LOCK`; no access check, limit or gate);
3. ledger above available (payments holding money): wait a day;
4. nothing left: `DELETE /cards/:id`, then `terminated`, `terminated_at`.
A refused move back waits a day. 30 days after the close began with the card still
closing: one `card_terminate_overdue` alert (marked in `failure_reason`), retries go on.
Sweeper `sweep_card_terminations` every 5 minutes (claim with `SKIP LOCKED` and a 5 minute
lease); `terminate_card` runs one step right after a close begins.

**Account deletion order:** `check_card_for_deletion` reads the card at Anchor first (no
lock held during the HTTP call; it stores the fresh balance), then the user row is locked
and re-checked, the wallet is locked and checked, and `close_for_deletion` locks the card
and starts the close in the same commit.

**Decisions and tradeoffs:**
- **Freeze needs no PIN, unfreeze and close do.** Stopping a card must be one tap; letting
  money move again, or closing, is a money operation (the 5 minute PIN token).
- **Account deletion refuses a card with money rather than moving it back.** Moving it back
  would land money in a wallet the deletion requires to be empty. The user moves it back
  and withdraws, like any balance. The check reads Anchor (available and held); the close
  step still moves back anything that lands later, and the anonymisation sweep refuses any
  balance.
- **Deletion closes the card at once**, not after the 30 day grace: a deleted user's card
  details may still be saved at merchants. Cancelling the deletion does not bring the card
  back (the user creates a new one).
- **A compliance frozen card is never closed by the user** (423), and moving money off it
  stays an approved admin action (C8). A `closed` account's close does move the money back
  to the balance, where existing holds and the closure process apply.
- **Rejected:** unfreezing at Anchor before the close's move back. Whether a frozen card
  can transfer out is undocumented (question A11); the step tries it frozen and a refusal
  waits a day and is alerted after 30.

## What's involved
| Area | Files |
|---|---|
| Model and migration | `app/db/models/card.py` (`terminate_requested_at`, `terminate_reason`), `alembic/versions/202612230002_card_terminate.py` |
| Services | `app/services/card_freeze_service.py` (new), `app/services/card_terminate_service.py` (new), `card_funding_service.py` (`unfund_for_close`), `card_service.py` (activation hook), `card_errors.py` (`CardUnfreezeRefused`), `user_access_service.py` (hooks), `account_deletion_service.py` (`CARD_DELETION_ERRORS`, the close) |
| API | `app/api/v1/endpoints/cards.py` (freeze, unfreeze, DELETE), `users.py` and `account.py` (deletion error codes) |
| Workers | `app/workers/tasks/card_tasks.py` (`sync_card_freeze`, `reconcile_card_freezes`, `terminate_card`, `sweep_card_terminations`), `app/workers/celery_app.py` (beat: every 5 minutes; 04:47 UTC daily) |
| Tests | `tests/services/test_card_freeze.py` (28 cases), `tests/api/test_cards.py` (+4) |
| Captures | `docs/captures/cards/54` to `69`, `scripts/capture_cards.py` phase J |

## Verification
- `tests/services/test_card_freeze.py` all passed (28 cases with the parametrised one): every plan test (user freeze and
  unfreeze, cannot lift compliance, reactivate lifts only ours, keeps the user's freeze,
  restrict and suspend freeze, failure does not undo the restriction, unfreeze not
  eligible, terminate moves back then cancels, account deletion closes the card, customer
  text has no AML words or dashes) plus failed lift, Anchor re-frozen by the reconcile,
  held payments and the 30 day alert, closed account, deletion refusals, the access hook.
- `tests/api/test_cards.py` 22 passed (4 new). Neighbours: card service, funding, payments,
  account deletion (service, Anchor, endpoints, soft delete), user access, Anchor freeze
  reconcile: 177 passed. `ruff check app tests` clean.
- **Opus review** (feature-dev:code-reviewer, opus) on `4ce5307a`: 1 high, 2 medium, 2 low,
  all fixed in `5bb1fa8f` with a pinning test each: never cancel on an unknown Anchor
  balance (high); the converge reads the access state under the card lock (medium);
  account deletion reads the card at Anchor first, unreadable refuses `CARD_BUSY`
  (medium); a lost freeze or unfreeze answer is read back (low); a user restricted before
  the converge ran cannot close the card (low). An automated security review then flagged
  that the deletion's card read commits mid flow: the user row is re-locked and re-checked
  after it (test `test_deletion_rechecks_access_after_the_card_read`).
- Migration `202612230002`: upgrade, downgrade to `202612230001`, upgrade on a scratch
  Postgres.
- Live captures 54 to 69 against the running app (fake card client). The compliance
  freeze in 63 to 67 is set directly in the scratch DB (the converge runs in Celery, which
  the harness does not run); the close step in 59 to 62 runs the real step code inside
  the server process.

## Operate / roll back
- Beat must run `sweep-card-terminations-every-5min` and `reconcile-card-freezes-daily`.
- Alerts to watch: `card_compliance_freeze_failed`, `card_compliance_unfreeze_failed`,
  `card_freeze_mismatch`, `card_unfreeze_refused`, `card_terminate_overdue`,
  `card_missing_at_anchor`.
- Roll back: revert the commit; downgrade `202612230002` drops two nullable columns
  (do it only when no card is `terminating`).

## Follow-ups
- Anchor questions: A11 (cancel with money on the card; can a frozen card transfer out),
  A6 (`cardStatus` after cancel). The fake answers `CANCELLED`.
- Admin compliance freeze and admin move back with approval: C8.
- A push for "your card was closed" is not sent (the move back's `card_unfunded` push is).
