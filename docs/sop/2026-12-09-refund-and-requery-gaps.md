# SOP: refund and requery gaps (2026-12-09)

> Status: PR open against `develop` (branch `fix/refund-and-requery-gaps`). Not yet on staging; the staging check is listed under Verification.

## What shipped
Four fixes to the money paths that decide whether a user gets their money back, plus a durable ops alert.

| Item | Before | After |
|---|---|---|
| (a) Refund over the KYC cap, Paystack wallets | `credit_refund_ex` credited with the raising policy: a refund that overshot the cap raised `KycCapExceeded`. The VTPass/Paystack webhooks answered 422 and the reconcile and admin paths deferred, so the tx sat `processing` with the user's money taken until ops raised the tier | Refund credits use `OverCapPolicy.LOCK`: credited in full, tx finalised, outbound spend locked (reason `over_cap`) until a KYC upgrade covers the balance. Same policy the transfer, DVA and Anchor paths already use |
| (b) Requery 4xx | After 5 consecutive 4xx answers the tx went terminal `failed` (reason `needs_ops_review`) with no refund, and dropped out of the sweep, so nothing could ever settle it | Stays `processing`, is flagged for ops once (`requery_rejected`), and keeps being requeried. See the decision below |
| (c) `_reconcile_bills` batch | `.limit(50)` with no ordering: a held backlog larger than one batch could pin the same rows each tick | Ordered by `meta.last_requery_at` (never-checked first), then `created_at` oldest first; every requery stamps the row, so the batch rotates |
| (d) Ops alerts | `delivered after tx finalized` and held-tx ERRORs were log lines only | One call, `flag_tx_for_ops`: durable flag on the row plus the ERROR line Sentry picks up. Review queue service for the admin console |

## Why
A refund is the user's own money. Anything that leaves it parked behind a cap check, a terminal state with no refund, or an unlucky batch slot is a customer-support incident and, for money held, a licence exposure. Item (d) closes the loop: an alert nobody can list is not an alert.

## Decision (b): what a requery 4xx means, and why it never fails or refunds
`ProviderPermanentFailure` on `/api/requery` is `_handle_response` seeing HTTP 4xx. That is VTPass (or an edge in front of it) rejecting **our call**: credentials, IP whitelist, a malformed request id, rate limiting. It says nothing about the bill. The purchase may have been delivered.

- Refunding on it would give the user the money **and** the service (the exact case `delivered after tx finalized` exists to catch).
- Failing the row without a refund (the old behaviour) takes the money and removes the row from the sweep: the worst of both.
- Policy already used for every other ambiguous answer (083, 087, 099, 015 inside the grace window, 5xx): **hold the money until the outcome is proven**.

So: count consecutive 4xx (`meta.requery_permanent_attempts`); at 5 (about 10 minutes) raise `requery_rejected` once; never transition. The row stays in the sweep, so when ops fixes the cause the next tick settles it by the normal paths (delivered becomes success, a proven failure refunds, 015 past 30 minutes refunds). A real answer resets the counter. The 6-hour `held_unresolved` alert still applies if it is somehow never answered. If ops confirms on the VTPass dashboard that a held bill failed, ops can use the existing admin manual refund (`POST /admin/refunds/{ref}/trigger`), which accepts bill rows in any state (it only rejects refund and funding rows, bank transfers and in-flight gift cards). Not exercised live here.

Rejected alternative: auto-refund after N 4xx. Rejected because a credentials/whitelist fault would refund every purchase in flight while VTPass delivers them.

## How (d): ops alerts without editing `admin.py`
- `app/services/ops_alerts.py`: `OpsAlertKind` (`held_unresolved`, `requery_rejected`, `delivered_after_finalized`, `gift_card_unresolved`); `flag_tx_for_ops(db, tx, kind, detail)` sets `meta.needs_ops_review = true`, appends `{kind, at, detail}` to `meta.ops_alerts` (once per kind), and logs `ops_alert kind=... ref=... status=... detail=...` at ERROR. Ids and the kind only, never a name or phone.
- The webhook's late-delivery branch, `_flag_held_for_ops` (reconcile bills) and the gift-card reconciler's `_flag_ops` all go through it. The existing log lines are kept.
- `list_needs_review(db, kind=None, limit, offset)` returns `{items, total, limit, offset}`, oldest first; each item has `reference, type, status, amount, user_id, kinds, created_at`. `resolve_review(db, reference, actor=, note=)` clears the flag and keeps an audit record in `meta.ops_review_resolved`; a new alert kind raises it again.

### Note for the admin plan (tb-aml-admin)
Not wired into any route or template on purpose. Suggested wiring: a "Needs review" chip on the transaction list calling `list_needs_review`; a "Mark reviewed" action calling `resolve_review` with the admin's email and a note; count in `needs_attention` on the overview. `meta.needs_ops_review` is also what the gift-card reconciler uses to skip rows, so resolving a flagged gift card releases it back to the sweep.

## What's involved
| File | Change |
|---|---|
| `app/services/refund_router.py` | `over_cap=OverCapPolicy.LOCK` on the Paystack refund credit |
| `app/workers/tasks/reconcile_tasks.py` | `_BATCH_SIZE`, `_stamp_requery_attempt`, ordering, 4xx hold + alert, counter reset, held flag via `flag_tx_for_ops` |
| `app/api/v1/endpoints/webhooks.py` | late delivery raises `delivered_after_finalized` |
| `app/workers/tasks/gift_card_tasks.py` | `_flag_ops` via `flag_tx_for_ops` |
| `app/services/ops_alerts.py` | new |
| `app/utils/masking.py`, `app/api/v1/endpoints/transactions.py` | `without_internal_meta`: ops-only meta keys (`needs_ops_review`, `ops_alerts`, `ops_review_resolved`, `last_requery_at`, `requery_permanent_attempts`, `requery_not_found_since`) are stripped from the customer transaction list and detail (the detail endpoint returned raw `meta`, so `needs_ops_review` already leaked; resolved records name an admin). Admin views keep them |
| No migration, no config. `meta` is JSON, so the new keys need no schema change |

## Verification
- Tests (CI is the authority for the full suite): `tests/services/test_refund_router.py`, `tests/services/test_ops_alerts.py`, `tests/workers/test_reconcile_bills.py`, `tests/api/test_webhooks_vtpass.py`, `tests/api/test_webhooks_paystack.py`, plus the gift-card, admin requery and spend-lock files: 146 passed locally.
- The three tests that pinned the old behaviour (VTPass webhook 422, Paystack `charge.failed` 422, reconcile defer on an over-cap refund) were rewritten to assert credit in full, finalised tx and `spend_locked`.
- Red first for the refund, requery, ordering, late-delivery and meta-leak tests (seen failing before the change).
- Adversarial Opus review: no blocking findings. Fixed from it: the VTPass webhook re-reads the tx with `populate_existing` under its lock (a stale identity-map row could miss a concurrent finalizer, so the late-delivery alert would not fire); the same alert kind may raise again after `resolve_review` (a resolved gift card must not re-enter the reconciler silently); a failing per-row stamp skips that row, not the batch; added a test that a deferred row does not stop the batch.
- Staging read (2026-12-09, before deploy): 0 transactions ever escalated to `failed` by the old rule, 1 held bill, 5 rows already flagged `needs_ops_review`, 0 wallets over-cap locked. So the old failure had not bitten yet; this is prevention.
- After deploy, check (read only): `docker compose exec -T -e PYTHONPATH=/app api python -c "from app.db.session import SessionLocal; from app.services.ops_alerts import list_needs_review; print(list_needs_review(SessionLocal(), limit=5, offset=0)['total'])"`. The over-cap refund and 4xx paths cannot be provoked on staging without VTPass cooperation; they are covered by the tests above.

## Operate / roll back
No flags. Revert the PR to restore the old behaviour; rows flagged in the meantime keep their `ops_alerts` keys, which nothing else reads. Alerts to watch in Sentry: `ops_alert kind=requery_rejected` means check the VTPass credentials and IP whitelist first.

## Follow-ups
- Wire the review queue into the admin console (admin plan).
- A user spend-locked by an over-cap refund unlocks only on a KYC upgrade (`clear_spend_lock_if_within_cap`); if that proves common, clear the lock automatically when the balance falls back under the cap.
- The now-unreachable `KycCapExceeded` branches on refund paths (webhook 422s, reconcile defer) are left as defensive code; remove once the funding paths no longer share them.
