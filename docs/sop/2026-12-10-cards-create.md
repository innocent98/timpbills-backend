# SOP: Create a virtual card with the fee (virtual cards plan Task C3, 2026-12-10)

> Status: **PR open to `develop`, not merged** (branch `feature/cards-create`, stacked on
> `feature/cards-models` #150, which is stacked on `feature/cards-anchor-client` #149).
> Behind `cards_enabled` (off). Built against the FAKE Anchor card client; going live needs
> a naira card product from Anchor (decision C1). No migration in this task.

## What shipped
`GET /api/v1/cards`, `POST /api/v1/cards` (202) and `GET /api/v1/cards/{id}`: a tier 2+
user on an Anchor wallet can create one virtual card. The ₦1,000 fee (setting
`card_creation_fee`) is taken first through the Anchor money path, then Anchor is asked
for the card. If Anchor refuses, or the card is not active within 30 minutes, the card is
`failed` and the fee is refunded exactly once. A `card.created` webhook and a 2 minute
sweeper move `creating` cards on.

## Why
Plan section 4.4 and Review Focus 4: the user pays before the card exists, so every way the
create can end must leave the money right: card active and fee kept, or card failed and fee
back (once), or card failed and nothing taken. A timeout at Anchor must never make a second
card.

## How
**Order of operations in `CardService.create`** (`app/services/card_service.py`):

1. Checks that write nothing: flag, eligibility (`tier`, `wallet_not_anchor`,
   `account_restricted`, `unavailable`), one live card, spend lock, the Anchor money guard
   (rollout plus the money-out kill switch), and **spendable** balance ≥ fee.
2. One commit: the `cards` row (`creating`) and
   the fee transaction (`card_fee`, `pending`), with a 5 minute lease in `next_attempt_at`. The partial unique index makes a second
   live card an `IntegrityError` → 409.
3. Fee debit: `AnchorMoneyService.debit_for_purchase` (user deposit → Master book transfer,
   under the user's Redis money lock). Completed → fee tx `processing`. Failed → card
   `failed`, nothing taken. Unknown → card stays `creating`; the book sweep decides.
4. Anchor create (`create_at_anchor`): an optimistic claim on `attempts`, so only one caller
   per attempt reaches Anchor. Every call after the first looks the card up by its
   description (`tb:<card id>`) before creating, so a timeout that did create a card is
   found, never duplicated. If the lookup itself is unsupported or down, it never creates
   blind.
5. `ACTIVE` → card `active`, fee tx `success`, push `card_ready`. `PENDING` → wait for the
   webhook or the sweeper. Refused (4xx) → `fail_and_refund`.

**Fee refunded at most once (`fail_and_refund`)**: row lock on the card; refunds only if
the fee tx is `processing` (money taken, not settled) and `fee_refund_transaction_id` is
empty; fee tx → `failed`; `refund_router.credit_refund_ex` (idempotent per original) stages
a Master → user book transfer and a `refund` row; the refund id is stored on the card
(unique column). Any second entry (webhook, sweeper, retry) returns `False`.

**Decisions and edge cases found while building:**
- **Narrow exception handling on the fee.** Only `PurchaseInFlight` and `WalletSpendLocked`
  (raised before anything is sent) mark the card "failed, nothing taken". Any other error
  may come after the send, so the card stays `creating` with an ops alert. The sweeper
  fails a fee left `pending` **with no debit book row** only after 30 minutes, under the fee
  transaction's row lock, and fails the card only if it actually failed the fee: the money
  service commits that row before the send, and a request cannot still be before that point
  30 minutes on (gunicorn `--timeout 60`, 20 s Anchor calls).
- **The rollout gate is part of eligibility** (`unavailable`). Found in the live capture:
  the unit suite forces the rollout to `public` in `conftest`, production defaults to
  `staff`. Without this a user outside the rollout passed eligibility and got a failed card
  plus a failed fee row.
- **The failed card message follows the refund row**: "is on its way back" while the
  refund is `processing`, "has been returned" once `success`, "No money left your balance"
  when nothing was taken. The first version said "has been returned" too early.
- **Late `card.created` after a refund cancels the Anchor card** (`_cancel_orphan`), so no
  live card exists for a refunded fee.
- **Opus review fixes (2026-12-10):**
  - *High:* the sweeper read the fee as pending, the debit completed before it locked the
    fee, and it still marked the card failed with no refund (fee kept, no card). Now the card
    is failed only when `_fail_unsent_fee` itself failed the fee.
  - *Medium:* the unsent-fee rule fired after the 2 minute lease, inside the window of a slow
    Master lookup (about 84 s worst case); it now waits 30 minutes. `CREATE_LEASE` raised to
    5 minutes so a slow retry (lookup with retries plus create) cannot be claimed twice.
  - *Medium:* a second Anchor card carrying our `tb:<id>` description is cancelled, not only
    alerted. The client lookup raises "cannot tell" when the list has a next page or holds
    another customer's cards, instead of answering "no card".
  - *Low:* a lookup error is "cannot tell", never a create refusal; a refused retry looks
    once more and sends any card found through `apply_anchor_card` (never a blind
    cancel: a webhook may have activated it meanwhile; a later security review caught the
    first version cancelling it).
  - The failed card message finds the refund wherever it came from (ours, or the money
    service's late path, by `meta.original_reference`).
- **Fee 0 is allowed** (setting range 0 to 10,000): no fee transaction, straight to Anchor.
- **The fee uses `spendable_balance`**: `WalletService.available_balance` when AML 6b
  (#145) is merged, else the wallet balance (`getattr` shim; no hard dependency on #145).
- **Not in the webhook replay set**: card events are pointers and the sweeper polls every
  `creating` card, so a lost event only delays activation.
- **Rejected:** creating the card before taking the fee (a card would exist for an unpaid
  fee and need a cancel on every fee failure); a per-request PIN (the money-ops 5 minute
  `X-Pin-Token` is reused, as for bills).

## What's involved
| File | Change |
|---|---|
| `app/services/card_service.py` | new: `CardService` (create, fee, Anchor create, apply, `fail_and_refund`, sweeper, webhook), eligibility, `card_view` |
| `app/services/card_errors.py` | new: `CardError` family with status, code and message |
| `app/services/card_alerts.py` | new: `card_alert` (ERROR log + ops email) |
| `app/services/card_events.py` | new: `card.created` handler (GET to confirm) |
| `app/services/anchor_events.py` | card handlers added to `EVENT_HANDLERS` (lazy import) |
| `app/services/notification_service.py` | events `card_ready`, `card_creation_failed` (transaction alerts, push only) |
| `app/api/v1/endpoints/cards.py`, `app/api/v1/api.py` | new router `/cards` |
| `app/workers/tasks/card_tasks.py`, `app/workers/celery_app.py` | `sweep_card_creates`, beat every 2 minutes |
| `scripts/capture_cards.py`, `docs/captures/cards/` | live capture harness and 22 captures |
| `docs/fe-integration-guide-cards.md` | new FE guide (C9's contract) |

Push copy: "Your virtual card is ready" / "Add money to your card from your balance to start
paying online." and "We could not create your card" / "Your ₦{fee} fee is on its way back to
your balance." (or "No money left your balance. You can try again.").

## Verification
- `tests/services/test_card_service.py` (34): eligibility and flag; fee then Anchor; one
  card; spendable balance; refused → refund once from every entry point; timeout found by
  description, not duplicated; lookup down → never creates blind; stale claim does nothing;
  PENDING → webhook → active; 30 minutes → refund and Anchor cancel; overdue but ACTIVE →
  never refunded; late `card.created` after refund → cancelled; unknown fee → waits, never
  refunds; fee not sent → failed unpaid; unexpected error → waits; pending fee with no row →
  failed after 30 minutes; zero fee; rollout and kill switch write nothing; failed messages;
  the review cases (fee moved mid sweep, debit row present, duplicate cancelled, refused
  retry cancels the earlier card, lookup refusal waits, late-path refund message).
- `tests/integrations/test_anchor_cards_client.py`: lookup with a next page or an ignored
  filter is "cannot tell".
- `tests/api/test_cards.py` (7): flag off 403; eligibility; 202 + same key → one fee; 409;
  PIN token and key required; another user's card 404; no card data in any response.
- Also run: `tests/api/test_webhooks_anchor.py`, `tests/services/test_notification_gating.py`,
  `tests/workers/test_aml_tasks.py`, `tests/services/test_card_settings.py`. Ruff check clean.
- **Live**: `scripts/capture_cards.py` against local uvicorn + scratch Postgres (migrated to
  head) with the fake: 22 captures covering flag off, eligibility, create active, replay,
  409, 402, 403 tier, 404 other user, refused → failed + refund row, PENDING → signed
  `card.created` webhook → active. No server errors in the run.

## Operate / roll back
- Off by default: `cards_enabled` false returns 403 on every `/cards` route. Turning it on
  also needs `ANCHOR_CARD_PRODUCT_NAME` set in the environment (else `unavailable`).
- The sweeper runs every 2 minutes on beat (`sweep-card-creates-every-2min`). Ops alerts:
  `card_create_unconfirmed` (gave up without confirming the card at Anchor: check Anchor
  for a card with description `tb:<card id>` and cancel it) and `card_fee_unexpected_error`.
- Roll back: revert the PR. No migration in C3; existing `cards` rows stay (C2 tables).

## Follow-ups
- Hardening in the shared money service (not changed here, owned by the Anchor money spine):
  `_debit_locked` does not lock the transaction and re-check `pending` before inserting the
  debit row and sending. Doing so would make "no row means nothing sent" hold without the
  30 minute margin, for every purchase. Raise with the lead.
- C4 funding, C5 payments, C6 freeze and terminate, C7 reveal, C8 reports and admin.
- Staging with `ANCHOR_CARDS_FAKE` keeps fake state per process (each gunicorn worker has its
  own fake), so a card made in one worker is unknown to another. Fine for unit and capture
  runs; a shared fake (Redis backed) is needed before staging device smoke (C10).
- `card_list_unsupported`: if Anchor has no card list by customer, a create timeout can only
  be resolved by the 30 minute give up plus the ops alert (question A for Anchor).
