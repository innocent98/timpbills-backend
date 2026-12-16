# SOP: Card payment reports and admin card routes (virtual cards plan Task C8, 2026-12-10)

> Status: **built on `feature/cards-admin`, held local** (stacked on
> `feature/cards-reveal`, C7, held with C4 to C7 for develop's head and the C2 migration
> re-chain). Built against the FAKE Anchor card client. Migration `202612230003`.

## What shipped
- **User:** `POST /api/v1/cards/{id}/payments/{payment_id}/report` with `{reason, note?}`.
  Returns **201** with `{report, card, message}`. `not_recognised` also freezes the card,
  as the user's own freeze. One open report per payment (409 `CARD_REPORT_EXISTS`).
- **Console:**

  | Route | Permission | What it does |
  |---|---|---|
  | `GET /admin/users/{user_id}/cards` | `cards.read` | Every card the user had. Why a card is held is shown only to `cards.freeze` |
  | `POST /admin/cards/{card_id}/compliance-freeze` | `cards.freeze` + step up | Hold the card (C15) |
  | `POST /admin/cards/{card_id}/compliance-unfreeze` | `cards.freeze` + step up | Lift the admin's hold only |
  | `POST /admin/cards/{card_id}/unfund` | `funds.hold` + step up | **202** with a `card.unfund` approval; a second admin approves |
  | `GET /admin/card-payment-reports` | `cards.read` | Reports, newest first; `status`, `user_id`, `limit`, `offset` |
  | `PATCH /admin/card-payment-reports/{report_id}` | `reports.resolve` | `with_anchor`, `resolved` or `rejected` (the last two need a note) |

- **New permissions:** `cards.read` (support, compliance, super admin) and `cards.freeze`
  (compliance, super admin).

## Why
- Plan 4.4 and C14: users need a way to flag a card payment, and support needs a queue
  to work those reports.
- C15 and 4.5: compliance must be able to hold a single card, and to empty a held card
  back to the user's balance. Holding the card must not depend on the user's account
  state.
- Tipping off: support must never learn why a card is held.

## How
- **An admin hold is its own column set** (`cards.admin_hold_at`, `_reason`, `_by`). The
  compliance converge (`CardFreezeService.converge`) now holds the card while the user's
  access state stops money out **or** while `admin_hold_at` is set. This means:
  - the daily reconcile never lifts an admin's hold;
  - lifting the admin hold never lifts a hold that comes from the access state;
  - lifting the admin hold never lifts the user's own freeze (Review Focus 3).
- **Hold, our side first.** In the same transaction as its audit row, the hold:
  - sets `compliance_frozen_at`;
  - marks `compliance_freeze_error = awaiting_anchor` when the card was not already held,
    so the converge treats the hold as a retry and calls Anchor.

  The route then runs the converge inline. If Anchor fails, the answer is
  `anchor_sync: "failed"`: the card stays held on our side, ops is alerted, and the daily
  reconcile retries.
- **The admin unfund is two people and never break glass.** `funds.hold` asks (only for a
  card held for compliance; otherwise 409 `CARD_NOT_HELD`, because the user can do it
  themselves), and a different `funds.hold` admin approves. The executor runs inside the
  approval's transaction: it re-checks the card, sets `cards.admin_unfund_at`, writes the
  `card.unfund` audit row and queues `admin_unfund_card` after the commit. The money moves
  in `CardFundingService.unfund_for_admin`:
  1. takes the user's money lock;
  2. reads the card fresh from Anchor;
  3. writes one unfund row for the whole available balance and clears the marker, in one
     commit;
  4. sends it.

  It is the same send, apply and sweep path as every card transfer. While a move back is
  still open, the marker stays. `sweep_admin_unfunds` runs with the every-minute transfer
  sweep and picks up a lost task or a busy card.

  Three rules keep an approved unfund from going wrong without anyone knowing:
  - **The worker re-checks the hold.** If the card is no longer held (for example the hold
    was lifted while Anchor was down), the marker is dropped and nothing moves: the user
    can move their own money now.
  - **A refused or absent move alerts ops** (`card_admin_unfund_failed`) and never pushes
    the user, who did not ask for it. The approval stays `executed` and the money stays on
    the held card; ops asks for a new `card.unfund` once the cause is fixed. The move is
    not retried on its own, so a refusal does not turn into a failed row every minute.
  - **A marker that cannot run for an hour alerts** (`card_admin_unfund_stuck`), then
    restarts its clock, so ops hears once an hour, not every minute.

  The move's history row carries `meta.card_move_origin = "admin"` so the failure path
  can tell it apart. That key is in `INTERNAL_META_KEYS` and stripped from every customer
  view: the user sees an ordinary "Moved from virtual card" row (no tipping off). The live
  capture caught the first version, which showed `origin: "admin"` in `/transactions`.
- **Report freeze.** A `not_recognised` report is committed first, then the card is frozen
  through the user's own freeze path. If the freeze fails, the report is kept, the answer
  shows the card unfrozen, and ops gets `card_report_freeze_failed`.
- **Need to know.** In the admin card view, `compliance` is `null` without `cards.freeze`.
  It holds the admin hold with its reason, the user's access state and reason code, the
  last converge error and the terminate reason. Support sees `held_for_compliance: true`
  only. A `card.unfund` approval is redacted to viewers without `cards.freeze`
  (`view_permission`).

**Decisions and tradeoffs:**
- **A new column set rather than reusing `compliance_frozen_at`.** The converge recomputes
  `compliance_frozen_at` from the access state, so on its own it cannot remember an
  admin's hold.
- **Who can resolve card reports: support, compliance and super admin** (the roles that
  hold `reports.resolve` today; finance does not). **`PATCH` reports uses the existing `reports.resolve`** (support, compliance, super
  admin: the people who already work transfer reports), not a third new permission. Gating
  a write with `cards.read` was rejected.
- **The unfund approval uses `funds.hold` on both sides.** That permission already gates
  wallet holds, and only compliance and super admin hold it.
- **The approval does not move money.** Executors run inside the approval's database
  transaction, and a card transfer needs the money lock and an Anchor call. The durable
  marker plus a worker keeps the HTTP call out of that transaction.
- **Report updates do not notify the user yet** (follow-up).

## What's involved
| Area | Files |
|---|---|
| Migration | `alembic/versions/202612230003_card_admin_hold.py` (4 nullable columns on `cards`, FK `admin_hold_by` to `admin_users`) |
| Model | `app/db/models/card.py` (`admin_hold_*`, `admin_unfund_at`) |
| Services | `app/services/card_admin_service.py` (new), `card_freeze_service.py` (converge `want`, reconcile candidates), `card_funding_service.py` (`unfund_for_admin`, `sweep_admin_unfunds`, `enqueue_admin_unfund`), `admin_approval_actions.py` (`card.unfund`), `admin_permissions.py` |
| API | `app/api/v1/endpoints/admin_cards.py` (new), `cards.py` (report route), `app/api/v1/api.py` |
| Worker | `app/workers/tasks/card_tasks.py` (`admin_unfund_card`; the transfer sweep also runs `sweep_admin_unfunds`) |
| Tests | `tests/services/test_card_admin.py` (19), `tests/api/test_admin_cards.py` (5), `tests/api/test_cards.py` (+2), pin tables in `tests/api/test_admin_audit_log.py` (`WRITE_CASES` +4) and `tests/api/test_admin_permissions.py` (`GOLDEN` +6, `REPRESENTATIVE` +2) |
| Masking | `app/utils/masking.py` (`card_move_origin` in `INTERNAL_META_KEYS`) |
| Captures | `docs/captures/cards/75` to `94`, `scripts/capture_cards.py` phase L (admin sessions made directly in Redis with a fresh second factor; payment rows inserted into the scratch DB; the approved unfund runs in the capture server, as the worker would; the limiter counters are cleared before the phase) |

## Verification
- Plan tests:
  - `test_report_not_recognised_freezes_card`;
  - `test_every_admin_card_route_has_permission` (plus the AML route sweep, `GOLDEN` and
    the role-by-permission matrix);
  - `test_admin_unfund_needs_approval` (support cannot ask; the maker cannot approve, not
    even with break glass; asking moves nothing; approval then worker moves the whole
    balance once);
  - `test_admin_writes_audited` (exact action list);
  - `test_support_role_cannot_see_compliance_reason` (service and HTTP).
- Also tested:
  - the admin hold survives the verify reconcile;
  - a failed hold stays held and is repaired;
  - lifting an admin hold keeps the user's freeze and an access state hold;
  - the sweep retries an unfund after Anchor was down;
  - the report state machine and note rule;
  - another user's card or payment is refused;
  - a freeze failure keeps the report.
- Review fixes, each with a test: `test_refused_admin_unfund_alerts_ops_not_the_user`,
  `test_admin_unfund_dropped_when_card_no_longer_held`,
  `test_stuck_admin_unfund_alerts_once_an_hour`; the history row hides the admin origin
  (in `test_admin_unfund_needs_approval`). Lead 12's ask:
  `test_only_an_admin_release_lifts_an_admin_hold`.
- Opus review (feature-dev:code-reviewer): 1 medium (a refused admin unfund was lost
  silently and pushed the user), 2 lows (the worker did not re-check the hold; a stuck
  marker never alerted). All three fixed in `723cdb06`.
- Live captures 75 to 94 (fake card client): reports 201, 409 and 404; admin hold 200 and
  409; the support view without the reason, the compliance view with it; the app's
  neutral view of a held card; support 403; unfund 202, self approve 403, approve 200, the
  card at 0.00 and the move in history; reports list, close without a note 422, resolve
  200; lift 200 (the user's own freeze stays).
- Migration `202612230003`: upgrade, downgrade, upgrade on a scratch Postgres DB.
- Local checks: ruff check (app, tests), ruff format on new files. Named test files: the
  C8 files, `test_card_freeze`, `test_card_funding`, `test_card_reveal`, `tests/api/test_cards`,
  the admin audit, permission and approval files, `test_admin_settings`. mypy on this Mac
  stops on a third party stub (`deprecated`), unrelated; CI runs it (continue on error).

## Operate / roll back
- Console work: support reads cards and works reports. Compliance holds or lifts a card
  and asks for an unfund; a second compliance or super admin approves it under
  `/admin/approvals`.
- Only an admin release (`compliance-unfreeze`, audited) lifts an admin hold: a user
  reactivation, the daily reconcile and the user's own unfreeze never do
  (`test_only_an_admin_release_lifts_an_admin_hold`).
- An approved unfund that did not run shows `admin_unfund_pending: true` in the admin card
  view. The transfer sweep retries it every minute.
- Roll back: revert the commit, then `alembic downgrade 202612230002`. Before downgrading,
  lift every admin hold (`compliance-unfreeze`), or the daily reconcile will lift those
  cards' freezes once the column is gone.

## Follow-ups
- Notify the user when their report is resolved or rejected (push copy, no dashes).
- AML rule hooks for reports (repeated `not_recognised` across users at one merchant).
- Raise a dispute with Anchor from the console: the `with_anchor` status is manual for now
  (Anchor question on card disputes).
- Whether Anchor allows a card transfer out of an `INACTIVE` (frozen) card is not known:
  the fake allows it (question A11 family). If Anchor refuses, the admin unfund fails
  visibly and ops sees the failed unfund row.
