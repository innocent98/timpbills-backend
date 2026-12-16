# SOP: Card payments, the payments list and the daily card reconcile (virtual cards plan Task C5, 2026-12-10)

> Status: **built on `feature/cards-payments`, held local** (stacked on
> `feature/cards-fund`, C4, which waits for develop's head for the C2 migration
> re-chain). Behind `cards_enabled` (off). Built against the FAKE Anchor card client. No
> migration (the `card_payments` table came with C2).

## What shipped
- `cardPayment.*` webhooks (authorized, declined, canceled, settled, refunded, adjusted,
  and reversed, which the docs imply) are confirmed with `GET /card-payments/:id` and stored
  in `card_payments` by Anchor's payment id. The card's cached balance is refreshed after
  each one.
- `GET /api/v1/cards/{id}/payments?limit=&cursor=`: the card's payments, newest first,
  with a keyset cursor. Open while the flag is off, like the card itself.
- A daily reconcile (`reconcile_cards`, 04:41 UTC) first backfills each card's latest 50
  payments from Anchor, then compares the card's balance at Anchor with our rows. A
  difference above ₦1 raises an ops alert with ids and kobo only.

## Why
Plan 4.3 paths 4 and 6. Card spend happens at Anchor, off our ledger: the user funded the
card earlier (C4), and a payment moves the card's own balance, never the wallet. We need
a read model for the app (what was spent, where, and whether it was refunded), the "spent
this month" figure, and a daily check that the card balance Anchor reports is what our
fundings and payments explain.

## How
**Path 4 (`CardPaymentService.on_payment_event`, `app/services/card_payment_service.py`):**
1. The webhook is a pointer. Read the payment with `GET /card-payments/:id`; `None` →
   `not_found`, and the handler raises `InboundNotReady` so the event is retried.
2. `upsert`: find our card by Anchor's card id (`unmatched` plus an ops alert if we do not
   hold it), lock the row by `anchor_payment_id`, and write what the GET says, so a late or
   repeated event writes the same row. A race on the unique column re-reads and updates.
3. Minor units become naira once (`_naira`); a second upsert of the same payment never
   divides again (the row holds naira, the input is always Anchor's minor units).
4. Refresh `balance_cached` from `GET /cards/:id` (best effort).

**Spent this month:** `card_service.payment_spend` (C3) already counts held authorisations
plus settled amounts, less refunds and reversals; declined and voided cost nothing. C5
fills the rows it reads.

**Path 6 (`reconcile`):** for every card in `active`, `frozen`, `compliance_frozen` or
`terminating`:
1. Skip a card with a fund or move back still open (it would show as drift until it
   settles).
2. Backfill: `list_card_payments(card, size=50)` and upsert each. Card events are not in
   the webhook replay set, so this is where a lost `cardPayment.*` is healed.
3. Read the balance at Anchor, store it, and compare with completed fundings minus
   completed moves back minus what each payment costs now. Above ₦1: `card_reconcile_drift`
   alert. An unreadable answer is `unreadable`, never drift.

**Decisions and edge cases:**
- **Card payments never move wallet money and are not `transactions` rows** (plan 4.2).
  `test_payment_events_never_touch_wallet` pins it.
- **The GET wins over the event name.** The event type is kept in `last_event` for support
  only; a backfilled row keeps the last event it had.
- **A payment that moves between cards** (same Anchor id, another card) is never followed:
  `card_payment_card_changed` alert.
- **Keyset cursor** (`transaction_date`, `id`, base64) rather than offset: new payments
  arriving while the user scrolls do not shift pages. A malformed cursor is 422
  `INVALID_CURSOR`.
- **Status is Anchor's value, lower case** (`authorized`, `settled`, `declined`,
  `voided`, `reversed`, `refund_requested`, `refunded`), so the app can map new ones.
- **Rejected:** writing card spend into `transactions` (it would double count against the
  wallet history, the money already left at funding); trusting the webhook body (Anchor
  sends a pointer; the plan's global rule).
- No Opus review: C5 moves no money (the plan marks it size M, no Opus).

## What's involved
| File | Change |
|---|---|
| `app/services/card_payment_service.py` | new: `CardPaymentService` (event, upsert, backfill, reconcile), `list_payments`, `payment_view`, cursor |
| `app/services/card_events.py` | `cardPayment.*` handler (seven event types) |
| `app/services/card_errors.py` | `CardBadCursor` (422 `INVALID_CURSOR`) |
| `app/api/v1/endpoints/cards.py` | `GET /cards/{id}/payments` |
| `app/workers/tasks/card_tasks.py`, `app/workers/celery_app.py` | `reconcile_cards`, beat `reconcile-cards-daily` 04:41 UTC |
| `scripts/capture_cards.py`, `docs/captures/cards/48..53` | phase I and 6 captures |
| `docs/fe-integration-guide-cards.md` | C5 section |

## Verification
- `tests/services/test_card_payments.py` (12): event confirmed by GET (the GET wins, not
  found is not stored); upsert by Anchor id (created, unchanged, updated); minor units
  converted once; spent this month with held, refunded, reversed and declined; payment
  events never touch the wallet; unmatched card alerts; every event type routed and
  `InboundNotReady` when not found; list newest first with a cursor and a bad cursor;
  reconcile drift alert with ids and kobo only; ₦1 tolerance and open moves skipped; a
  lost webhook healed by the reconcile; an unreadable list is not drift.
- `tests/api/test_cards.py` (18, 2 new): payments list paged, bad cursor 422, open with
  the flag off; another user's card 404.
- Also run: `tests/services/test_card_funding.py`, `tests/services/test_card_service.py`,
  `tests/api/test_webhooks_anchor.py`, `tests/api/test_webhooks_anchor_money_in.py`,
  `tests/workers/test_anchor_replay.py`, `tests/workers/test_aml_tasks.py`,
  `tests/workers/test_anchor_book_sweep.py` (177 passed together). Ruff clean.
- **Live:** `scripts/capture_cards.py` phase I against local uvicorn and scratch Postgres
  with the fake: signed `cardPayment.*` webhooks, the list, the next page, the bad cursor,
  the card summary, another user's card.

## Operate / roll back
- Beat `reconcile-cards-daily`. Alerts: `card_reconcile_drift` (compare the card's
  transfers and payments at Anchor with ours; ids and kobo in the alert),
  `card_payment_unmatched` (a payment on a card we do not hold),
  `card_payment_card_changed`.
- Roll back: revert the PR. No migration; `card_payments` rows stay (read model).

## Follow-ups
- A card with more than 50 payments a day relies on the webhook; the drift alert still
  catches a gap. Raise `BACKFILL_SIZE` or page the list once Anchor documents paging.
- Anchor questions A6 (webhook relationship name `cardPayment`, units) and A2 (sandbox).
- AML rules on card spend (high risk categories, repeated declines, fund then spend
  cycles) read `card_payments`; they belong to AML Task 7's registry.
