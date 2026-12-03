# SOP: credit inbound Anchor Payments (2026-12-03)

> Status: MERGED to `develop` and live on staging: PR #68 (`41d9cab`, 2026-12-03, on Adebayo's own "merge #68"; CD run 47139795051). This fixes a gap in phase 3 (#66, `51a135c`) found live on staging. Production stays off (phase 3 call L7).

## What shipped
A bank transfer into a user's Timpbills account number is now credited to their wallet. On Anchor, this kind of transfer arrives as a **Payment**, announced only by a `transaction.created` webhook. Phase 3 credited only `nip.inbound.completed` and the `/inbound-transfers` list, so this money used to show up only as a balance drift.
- Brief, with the live-probed shapes and binding decisions: `.superpowers` workspace (not committed). The decisions are summarised below.
- Evidence: sandbox captures 29 to 37 (`timp/docs/research/anchor-sandbox-captures/2026-12-03-phase3/`), and staging captures [S-11] to [S-15] in `docs/fe-integration-captures/anchor-phase3-staging/` (PR #67).
- Ledger: `timp/docs/ledgers/2026-12-03-anchor-phase3-money-in/progress.md`.

## Why
- **Root cause:** a customer's account number is an Anchor **VirtualNuban**, and a transfer into it becomes a Payment. The Payment then settles into the deposit account as an `NIPTransaction` with `transactionType: "Settlement"`. Anchor sends only `transaction.created` for it, and no inbound transfer is ever created.
- **How it slipped through:** the sandbox's "Simulate Transfer" makes a book transfer from Master, and we could not simulate a NIP inbound from code, so phase 3 was built and tested against the documented `nip.inbound.*` path. The real path only appeared once Adebayo found the dashboard's inbound simulation. It calls `POST /transaction-notification`, which our API key can call too.
- **Caught by:** the phase 3 drift check flagged the money (`suspect`, then `open`), as designed.

## How
| Decision | Why / alternative rejected |
|---|---|
| `transaction.created` is a pointer. Fetch the transaction, then `GET /payments/{id}?include=PaymentSettlement`, and decide only from those fetches | A forged body cannot move money |
| Credit only an `NIPTransaction` with `transactionType == "Settlement"` and `direction == "Credit"` that has a `payment`, whose `settlementAccount` maps to an **active** Anchor account, and whose settlements are all `COMPLETED` | Book transactions and debits are ignored (book transfers are phase 4) |
| Amount = `sum(settledAmount) / 100`. If it differs from `amount - fee`, do not credit: log ERROR `anchor_payment_amount_mismatch` and let the drift flag it | The mirror must equal what reached the account. With fee 0 (sandbox) this is the gross amount |
| Idempotency key = Payment id, on both unique keys: `payments.provider_reference` and `wallet_credit_keys.key` = `anchor_py:<id>` | Webhook, replay and backstop all key on the same fact, so none can double-credit |
| Staged rows and `processed=true` commit together (phase 3 dispatcher contract). An unsettled payment raises `InboundNotReady` and is retried by the 2-minute replay | No half-applied credit |
| Unknown account, not found, non-settlement transaction and amount, account or currency mismatch are marked processed with `last_error = "ignored:<outcome>"`, logged at WARNING (ERROR for a mismatch) with ids only | No retry loops on rows that can never credit |
| Backstop: the 5-minute reconcile also reads `GET /payments?accountId=<deposit>&size=20` and applies settled payments older than 5 minutes | `settlementAccountId` is ignored by Anchor (probe 33); `accountId` filters (probe 34) |
| Credit whatever `wallets.provider` is and whatever the Anchor account's `status` (mapped by `deposit_account_id`, like the `nip.inbound` path) | Same rule as phase 3's final review I2: money that lands must be credited. A freeze limits spending, not crediting (Opus I1; the brief first said "active") |
| The settlement transaction's account must equal the payment's `settlementAccount`, and the currency must be NGN; otherwise ERROR (`anchor_payment_account_mismatch` / `anchor_payment_currency_unsupported`) and no credit | Fail closed on anything we cannot reason about (Opus M1, M4) |
| The backstop skips an unreadable list item, or a payment it cannot fetch, with a WARNING (ids only); the drift check always runs | One bad payment must not switch off the safety net for the whole account (Opus I2) |
| A 404 whose detail says "endpoint" is a routing error, so it retries and is not taken as "not found" | A moved Anchor path must not silently ignore every event (Opus M3) |
| Mirror above Anchor logs ERROR `anchor_drift_overcredit` on the first pass | Pages at once if production ever credits one transfer on both paths (Opus I3) |
| The `nip.inbound.completed` handler and the `/inbound-transfers` backstop are kept | Production may still send them |
| One shared flush-only `_credit` helper is used by the old and new paths | Old keys and behaviour unchanged |

## What's involved
| Area | Files |
|---|---|
| Anchor client | `app/integrations/anchor/client.py` (`get_transaction`, `get_payment`, `list_payments`), `schemas.py`, `fake.py` (`add_payment`, `settle_payment`, `add_transaction`) |
| Credit | `app/services/anchor_inbound_service.py` (`apply_transaction`, `apply_payment`, shared `_credit`) |
| Webhook | `app/services/anchor_events.py` (`handle_transaction_created`, `transaction.created` in `ANCHOR_MONEY_EVENT_TYPES`), `app/api/v1/endpoints/webhooks.py` (ignored outcomes marked processed) |
| Backstop | `app/services/anchor_reconcile_service.py` (`_backstop` also lists payments) |
| Tests | `tests/services/test_anchor_inbound_payment_service.py`, `tests/integrations/test_anchor_client_payments.py`, `test_anchor_fake_payments.py`, plus the touched phase 3 tests |

No migration. No mobile change: the transaction meta keeps the phase 3 FE contract (`funding_channel: "anchor_nip"`, sender fields, `narration`) and adds `anchor_payment_id` and `payment_reference`.

## Verification
- TDD; the RED state was seen at each step. Locally, 139 tests passed in the touched files; `ruff check` is clean.
- Sonnet task review: approved. Opus whole-diff review: 0 Critical, 3 Important, 7 Minor, with no double-credit path. Fix wave 1 (`92441cc`) addressed I1 to I3 and M1, M3, M4, and an Opus re-review approved it. The remaining minors are in the ledger.
- **Live on staging (2026-12-03), FE guide captures [S-16] to [S-23]:**
  - The 2-minute replay at 15:36 UTC processed the 4 stored `transaction.created` rows. Test user 1's `179630939911820-anc_py` was credited ₦100 once (`credit_source: replay`). The three probe-account payments came out `ignored:unknown_account`, each with one WARNING and ids only.
  - The 15:40 reconcile pass updated the same drift row in place (60,000 to 50,000 kobo, passes 9 to 10). The ₦500 left is the book transfer phase 4 handles.
  - One code-driven ₦100 `POST /transaction-notification` was credited by the webhook about 2 s after Anchor created the payment, with 0 retries. Push (`fcm`) and email (`resend`) were both `sent`, and the wallet went to ₦200.00.
  - Live finding: `session_id` is `null` on Payment credits. The app already hides the Session ID row when it is null.

## Operate / roll back
- Watch:
  - `anchor_payment_amount_mismatch` (ERROR);
  - `anchor_payment_unknown_account` (WARNING; expected for sandbox probe accounts);
  - `anchor_drift_open`;
  - `anchor_drift_overcredit` (ERROR). Phase 4 (`docs/sop/2026-12-04-anchor-phase4-money-out.md`) turned card top up off for `anchor` wallets (L2; spec 5.9 and the 5.10 card floor are superseded): a late card charge is flagged `needs_ops_review` and never credited, so it no longer trips this. A Paystack DVA inflow into an `anchor` wallet still can (known gap), so check the user's DVA activity before treating it as a double credit.
- Roll back by reverting the PR. Credits already made stay; they are correct ledger entries with unique keys.

## Follow-ups
- Device smoke passed 2026-12-03 (two more ₦100 credits on the staging APK; see the phase 3 SOP Verification). Anchor's `transaction.created` latency was 1 to 41 s; the 5-minute `/payments` backstop covers a lost webhook.
- **Production gate (Opus I3):** before turning production on, get Anchor's written confirmation that one bank transfer never shows up both as an `InboundNIPTransfer` and as a `Payment`. Both credit paths are live, each with its own keys (`anchor:` and `anchor_py:`), so such an overlap would credit twice. The `anchor_drift_overcredit` ERROR is the guard until then.
- **Live levy (M5):** if production settles `amount - fee - levy` and the levy is not in `fee`, every inbound of ₦10,000 or more becomes `amount_mismatch` (fails closed, with ERROR and drift). Check this first in the live ₦10,000 test.
- **Stale settlements (M2):** a settlement left FAILED or REVERSED keeps the payment `not_completed`. The webhook row gives up after 10 attempts with an ERROR, then the backstop retries quietly. Confirm Anchor's terminal settlement statuses.
- **`not_found` on the webhook (M6):** it is final, and only the 5-minute backstop recovers it. Revisit if Anchor's GET lags its webhooks.
- `list_payments` reads only the newest 20 per account per pass. Enough at the 5-minute cadence; paginate if volumes grow.
- Book transfers (`book.transfer.*`, Master refunds) are phase 4.
