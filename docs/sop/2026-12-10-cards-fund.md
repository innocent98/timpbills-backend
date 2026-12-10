# SOP: Add money to a virtual card and move it back (virtual cards plan Task C4, 2026-12-10)

> Status: **built on `feature/cards-fund`, held local** (stacked on `feature/cards-create`
> #156, with `origin/develop` and `origin/feature/pockets-ledger` #151 merged in). Not
> pushed until the lead gives develop's head for the C2 migration re-chain (two Alembic
> heads until then). Behind `cards_enabled` (off). Built against the FAKE Anchor card
> client. No migration in this task.

## What shipped
`POST /api/v1/cards/{id}/fund` and `POST /api/v1/cards/{id}/unfund` (both 202). Fund moves
money from the user's balance to their card (PIN token, idempotency key, the shared
transfer gate, daily and monthly limits). Unfund moves it back (no PIN, no gate, works
with the flag off). Every move is a `card_transfers` row (the outbox) plus a
`card_funding` or `card_unfunding` transaction. A `cardTransfer.*` webhook and a one minute
sweeper settle moves Anchor did not finish at once.

## Why
Plan section 4.5 and Review Focus 5: a fund is money out of the user's Anchor deposit to
the card. The wallet mirror must be debited exactly once and only when Anchor confirms,
nothing else may spend the same naira while Anchor works on it, and a lost answer must
never be sent twice or failed while the money may already have moved.

## How
**Fund (`CardFundingService.fund`, `app/services/card_funding_service.py`):**

1. Under the user's Redis money lock (`anchor:money:<user>`), checks that write nothing,
   in order: spend lock, card `active` and not frozen, amount ≥ `min_funding`,
   `spendable_now` (available balance minus holds, pockets **and money already on its
   way out**), the daily sending limit (`card_funding` is a counted type), the monthly card
   limit (`funded_this_month`), the tier cap on wallet plus card balance (decision C9),
   then `TransactionGate.enforce(rail="card_funding", counterparty_key="card:<uuid>")`
   (Night Shield, Large amount check, admin holds; 428 step up).
2. One commit: the `card_transfers` row (`pending`, `direction=fund`, unique `reference`
   `tbcard<hex>`) and the transaction (`pending`), with a 5 minute lease.
3. Send to Anchor (`POST /card-transfers`). Completed → `_complete_locked`; pending →
   `submitted`, wait; refused (4xx other than 408 and 409) → `_fail_locked`; anything
   else (timeout, 5xx, 408, 409, status 0) → **unknown**: stays open, looked up later.
4. `_complete_locked` (lock order: transfer row, transaction, wallet): debits the wallet
   mirror once, keyed `card_transfer:<row id>` (`WalletCreditKey`) with
   `ForcedDebit.anchor_mirror`; transaction `success`; card balance refreshed from Anchor;
   push `card_funded`.

**Overspend guard:** `AnchorMoneyService.in_flight_outbound_total` now counts fund rows in
`pending` or `submitted`, so P2P, bills, NIP and pockets see the money as gone from the
moment the row is written. `tests/pg/test_card_funding_concurrency.py` races fund against
P2P on a real Postgres.

**Unfund:** same row and transaction, `direction=unfund`; credit on completion with
`OverCapPolicy.LOCK`. Checks: card not `creating`/`closing`/`closed`, amount ≤ the card
balance read live from Anchor (503 `CARD_PROVIDER_UNAVAILABLE` if it cannot be read),
refused on a card we hold or a restricted user (neutral copy). No PIN, no gate, no limit:
the user can always empty a card (plan section 9).

**Lost answers, never re-sent:** the sweeper (`sweep_card_transfer_rows`, every minute,
`SKIP LOCKED` claims) looks a row up by its reference. The **absent rule** (3 lookups and
10 minutes with no trace → failed, nothing moved) is gated by
`ANCHOR_CARD_TRANSFER_LOOKUP_CONFIRMED` (default **off**): Anchor has not confirmed that
looking a card transfer up by our reference is reliable (question A6). While off, the
money stays set aside and ops gets one `card_transfer_unresolved` alert.

**Reopen:** a row failed as absent that Anchor later shows as completed is reopened
(transaction back to `pending` through a `TransactionEvent`, `attempts` reset to 1), the
reopen is committed, then completion runs. If the mirror is short by then, spending is
locked and ops alerted (`card_funding_mirror_short`), as the NIP path does.

**Decisions and edge cases:**
- **A failed move answers 422** (`CARD_FUNDING_FAILED` / `CARD_UNFUNDING_FAILED`), not a
  202 with `failed`: the client gets a clear error, the history keeps the failed row.
- **Unfund works with the flag off** (plan section 9), even though `GET /cards` is behind
  the flag. Flagged to the lead: the app needs the card id from somewhere when the flag is
  off (keep `GET /cards` open for users who hold a card, or accept it).
- **Monthly limit counts pending and finished fundings;** unfunding does not give it back
  (capture 30).
- **Daily limit error code is `TRANSFER_LIMIT_EXCEEDED`** (the shared P2P mapping), not the
  plan's `LIMIT_EXCEEDED`. The FE guide says so.
- **Webhook relationship name:** read under `cardTransfer`, `card_transfer` or `transfer`
  (Anchor's docs do not name it; question A6). A transfer we do not know raises
  `InboundNotReady` so the webhook is retried.
- **Rejected:** debiting the mirror at send time and crediting back on failure (a refund row
  for every failed move, and a window where the mirror says the money left when it did
  not); re-sending on a lost answer (a second real transfer).

**Opus review fixes (2026-12-10, commit `1e4aabd1`):**
- *High:* a 500 or 408 from Anchor was read as a refusal and failed the row while the money
  may have moved. Now `_maybe_landed` treats status 0, 5xx, 408 and 409 as unknown.
- *High:* the absent rule leaned on an undocumented by-reference lookup. Now behind
  `ANCHOR_CARD_TRANSFER_LOOKUP_CONFIRMED`, with an alert on every absent failure.
- *Medium:* a reopen was rolled back with the rest when completion hit mirror short. The
  reopen now commits first, and mirror short locks spending.
- *Medium:* an amount mismatch alerted on every pass. Now once, then the row waits 30
  minutes.
- *Low:* a reopened row kept its old lookup count; reset to 1.

## What's involved
| File | Change |
|---|---|
| `app/services/card_funding_service.py` | new: `CardFundingService` (fund, unfund, send, apply, reopen, sweeper, absent rule, alerts), `transfer_view`, `transfer_reference` |
| `app/services/anchor_money_service.py` | `in_flight_outbound_total` counts open fund rows |
| `app/services/card_errors.py` | `CardAmountTooLow`, `CardMonthlyLimit`, `CardBalanceLimit`, `CardBalanceTooLow`, `CardFundingFailed`, `CardUnfundingFailed` |
| `app/services/transaction_facts_service.py` | `card_counterparty` (`card:<uuid>`) for the gate |
| `app/services/card_events.py` | `cardTransfer.created/.completed/.failed` handler (GET to confirm) |
| `app/services/notification_service.py` | events `card_funded`, `card_funding_failed`, `card_unfunded`, `card_unfunding_failed` |
| `app/api/v1/endpoints/cards.py` | `POST /cards/{id}/fund`, `POST /cards/{id}/unfund` |
| `app/workers/tasks/card_tasks.py`, `app/workers/celery_app.py` | `sweep_card_transfer_rows`, beat every minute |
| `app/core/config.py` | `ANCHOR_CARD_TRANSFER_LOOKUP_CONFIRMED` (default False) |
| `tests/pg/conftest.py` | thread safe fake wraps `create_card_transfer` |
| `tests/services/test_available_balance_paths.py` | `card_service.py` joins the allowed `debit_for_purchase` callers (C3 fee) |
| `scripts/capture_cards.py`, `docs/captures/cards/23..41` | phases E, F, G and 19 new captures |
| `docs/fe-integration-guide-cards.md` | C4 section |

Push copy: "Money added to your card" / "₦{amount} is now on your virtual card.";
"We could not add money to your card" / "Nothing left your balance."; "Money moved to
your balance" / "₦{amount} is back in your balance."; "We could not move money from your
card" / "Your card balance has not changed."

## Verification
- `tests/services/test_card_funding.py` (28): mirror debited only on completed; a replayed
  event debits once; failed and refused move nothing; daily limit, monthly card limit, holds
  and pockets, tier cap on wallet plus card; gate step up and hold; fund racing P2P;
  refusals write nothing; the card out fact for the gate; unfund credits once and is never
  refused over cap, counts no limit, allowed when the user froze the card, refused when
  compliance froze it, cannot exceed the card balance, works with the flag off; a lost
  answer resolved by reference; absent rule; absent then found reopens and books; mismatch
  not applied and alerted once; stuck alert once; reference is ours; 500 is unknown; absent
  never failed while the lookup is unconfirmed; reopen that cannot book locks spending.
- `tests/api/test_cards.py` (15, 8 new): fund 202 and idempotent; PIN token required;
  failed → 422 and nothing moved; error codes; step up 428; unfund 202 with the flag off;
  unfund above the card balance; another user's card 404.
- `tests/pg/test_card_funding_concurrency.py`: fund and P2P racing on Postgres cannot
  overspend.
- Also run: `tests/services/test_card_service.py`,
  `tests/services/test_available_balance_paths.py` (60 passed together with the API file).
  `ruff check app tests` clean.
- **Live:** `scripts/capture_cards.py` against local uvicorn + scratch Postgres (`alembic
  upgrade heads`) with the fake: captures 23 to 41 (fund, replay, 401, 422 minimum, 402,
  monthly 422, unfund no PIN, unfund 402, history, 404, step up 428, pending → signed
  `cardTransfer.completed` webhook → card balance, failed 422 and failed history row). No
  server errors.

## Operate / roll back
- Off by default (`cards_enabled`); unfund stays open by design.
- Sweeper: beat `sweep-card-transfers-every-minute`. Ops alerts: `card_transfer_stuck`
  (open over an hour), `card_transfer_unresolved` (no trace while the absent rule is off:
  check Anchor for reference `tbcard<hex>`), `card_transfer_absent_failed`,
  `card_transfer_found_after_absent`, `card_transfer_completed_after_fail`,
  `card_transfer_mismatch`, `card_funding_mirror_short` (spending locked: reconcile the
  mirror), `card_transfer_unmatched`.
- Turn on `ANCHOR_CARD_TRANSFER_LOOKUP_CONFIRMED` only after Anchor confirms the lookup by
  reference (question A6).
- Roll back: revert the PR. No migration; open `card_transfers` rows keep their money set
  aside until settled, so settle or fail them by hand before reverting.

## Follow-ups
- **`GET /wallet` `available_balance` does not subtract pending fundings** (capture 37:
  9,000 shown, 6,000 spendable). Same for every in-flight outbound move. Raise with the
  lead: expose a `spendable` figure or subtract in-flight.
- **The C9 inbound credit cap does not count the card balance** (`wallet_service` credit
  path); fund and unfund do. Follow-up in the wallet service.
- Unfund with the flag off vs `GET /cards` behind the flag (see decisions).
- Anchor questions: A2 (card sandbox), A6 (lookup by reference, webhook relationship name).
- C5 payments, C6 freeze and terminate, C7 reveal, C8 reports and admin.
