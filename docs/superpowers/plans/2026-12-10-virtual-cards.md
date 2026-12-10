# Virtual Cards on Anchor (Implementation Plan)

> **STATUS: APPROVED 2026-12-10 09:56 WAT by Adebayo ("approve all", "C1 okay"): C1 to C16 = the recommended defaults, plan as written.** C1: build our side against the fake card client now; go live only with a naira card. Open items that do not block the build: Anchor's answers A1 to A11 (A1 and A2 block going live), AML Q17. Nothing here changes production; everything is built and proven on staging behind the `cards_enabled` setting.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task by task. Steps use checkbox (`- [ ]`) syntax. Every task follows the same loop (write the failing test, see it fail, write the code, see it pass, commit); it is stated once here and not repeated per task.

**Goal:** Give a verified user one virtual card they can create from the Cards tab, see, freeze, fund from their Timpbills balance and use online, with every naira that moves between the wallet and the card going through the same outbox, limits, gate and AML controls as every other money path.

**Architecture:** A new `AnchorCardClient` interface (real client plus `fake.py`, the pattern every Anchor phase used) and a `CardService` on top. Anchor's documented model is a **prefunded card**: the card has its own balance, filled from the user's Anchor deposit account by a `CardTransfer` and emptied back the same way. We treat a funding as an outbound money move (an outbox row like phase 4's `anchor_book_transfers`; the wallet mirror is debited only when Anchor says `COMPLETED`) and an unfunding as an inbound one. Card payments spend the card balance, not the wallet, so they never touch `wallets.balance`; we record them from `cardPayment.*` webhooks, always confirmed with `GET /card-payments/:id` (the webhook is a pointer, as everywhere else). The ₦1,000 creation fee is an ordinary purchase debit to Master (`debit_for_purchase`), refunded if Anchor cannot create the card.

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Celery beat, Redis money lock, httpx, pytest. Mobile: Flutter (`timpbills` repo), screens from the 2026-12-09 handoff.

**Inputs this plan argues from:**
- Feasibility note `docs/specs/2026-12-10-anchor-cards-savings-feasibility.md` (sections 2, 6, 7, 8, 9.2, 9.3).
- Anchor's cards docs, re-read 2026-12-10 (section 2 below, every claim with its link).
- AML plan `docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`: the transaction gate (4.2, Task 6b), user access states and the Anchor freeze converge (4.1, Task 5b), the follow-up "card freeze wiring" (section 7), and Anchor question Q17 (section 2).
- UI handoff `docs/UI-handoff/Timpbills App.html` (Cards tab) and `SCREEN-INVENTORY-2026-12-09.md` row "Cards".

## Global Constraints

- **No AI attribution anywhere in git or GitHub.** No branch name containing `claude`. Branch names are given per task.
- **Backend PRs go to `develop`; mobile to `timpbills` `main` by PR.** Builders open PRs and never merge; the lead merges on Adebayo's own "merge #N".
- **Local checks only:** `poetry run ruff check` on touched files, the touched test files, and the migration round trip on a scratch Postgres (remove the container after). Never the full suite, a shard, e2e, coverage or image scans on this Mac; CI runs them. A run not finished in a few minutes is killed. One heavy job at a time. Every sub-session brief repeats this rule.
- **Card numbers never touch our servers.** We never store, log, return or send to Sentry a PAN, CVV, expiry or card PIN, and never proxy Anchor's `GET /cards/details`. Only `last4`, the masked PAN and Anchor's card id are stored (decision C7).
- **Never log** BVN, NIN, full account numbers, phone numbers, emails, reveal tokens or Anchor bodies. Ids, enums and kobo only.
- **The webhook is a pointer.** Every `card.*`, `cardTransfer.*` and `cardPayment.*` event is confirmed by a GET to Anchor before any state changes. A pending answer is never treated as moved money (Anchor's own instruction on the card transfers page).
- **Money is `Decimal` naira (`NUMERIC(14,2)`) in our database and integer minor units at the Anchor edge.** Never floats. Card payment amounts are documented as minor units; card transfer units are not documented (question A6), so the client converts in one place and a test pins it.
- **Fail closed for stored restrictions** (access state, wallet holds, card compliance freeze), fail open for the rule gate, exactly as the AML plan.
- **Tipping off is forbidden.** A card frozen by compliance shows the user only the neutral text in section 4.8.
- **Copy for users:** no em dashes, en dashes or hyphens in any user-facing string; design-system components; full-width bottom sheets.
- **Alembic:** chain from the develop head at build time (`202612200002` on 2026-12-10; re-check), filename `YYYYMMDDNNNN_<desc>.py`, one head, upgrade, downgrade, upgrade on a scratch Postgres.
- **Docs per PR:** SOP in `docs/sop/`, FE guide `docs/fe-integration-guide-cards.md` from **live staging captures only** (gaps labelled inline). The lead ticks `docs/checklist/master-build-checklist.md`; builders do not edit it.

## Review Focus

Easy-to-miss failure modes; each has a pinning test in the owning task.

1. **The mirror moves before Anchor does.** A card funding that debits `wallets.balance` on a pending answer, or twice on a replayed `cardTransfer.completed`, leaves the mirror below Anchor. Debit only on a confirmed `COMPLETED`, once, keyed by the outbox row (Task C4).
2. **Card balance escapes the controls.** A funding must pass the spend lock, the access state, wallet holds and pockets (through `available_balance`), the daily outbound limit, the monthly card limit and the transaction gate, all inside the user's money lock (Task C4).
3. **A compliance freeze lifted by the user.** The user's own unfreeze must never lift a freeze compliance placed, and a reactivation must lift only a freeze we placed for compliance (Task C6, the same rule as `anchor_freeze_service`).
4. **Fee taken, no card.** The ₦1,000 fee is refunded exactly once when Anchor refuses or never activates the card, and never refunded when the card did get created (Task C3).
5. **A reveal token that outlives its purpose.** Minted only after a fresh PIN or biometric check, for the user's own active card, never logged, never stored (Task C7).

---

## 1. Decisions (all approved at the defaults, 2026-12-10)

Plain words, one line each.

| # | The question in plain words | Recommended default |
|---|---|---|
| C1 | Anchor's docs only show **dollar (USD) cards**. Do we build only if Anchor gives us a **naira** card? | Yes. Build our side now against a fake, but go live only with a naira card. If Anchor offers only dollar cards, we stop and bring it back to you, because a dollar card is a different product (exchange rates, CBN foreign exchange rules, a lawyer's view). |
| C2 | The handoff says the card **"spends straight from your balance"**. Anchor's docs describe a card with **its own balance** that we top up from the user's balance. Which do we build? | A card with its own balance (the only model Anchor documents). The app gets an "Add money to card" step and a "Move back to balance" step. A card that spends straight from the account would also ignore our holds and savings pockets, because Anchor would approve payments against the whole account. |
| C3 | Who can get a card? | Tier 2 and above only (BVN and ID verified), account in normal standing, Anchor wallet. |
| C4 | How many cards per person? | One. A second card only after the first is deleted. |
| C5 | The **₦1,000 creation fee** | Keep it: taken from the balance when the user taps Create, paid to our Master account, given back in full if Anchor cannot make the card. No monthly fee, no fee to add or remove money. |
| C6 | The **₦200,000 limit** on the card screen | Means: at most ₦200,000 can be added to the card in a calendar month. Stored as a setting so you can change it through the approval flow. |
| C7 | **Showing the card number.** Our servers can either fetch the number and pass it to the app, or the app can fetch it straight from Anchor with a short pass we get for it. | The app fetches it straight from Anchor with a 5 minute pass, after the user enters their PIN or uses their fingerprint or face. Our servers never see the number, which keeps us out of card security audits (PCI). If Anchor says no, we come back to you. |
| C8 | Does money added to a card count toward the **daily sending limit**? | Yes. Adding money to a card is money leaving the wallet, like a transfer. Moving it back does not use any limit. |
| C9 | Does money sitting **on the card** count toward the **tier balance limit** (₦200,000 for tiers 0 and 1, ₦500,000 for tier 2)? | Yes: wallet plus card must stay within the tier limit. Only tier 2 and 3 users hold cards (C3), so in practice this is the ₦500,000 tier 2 limit. |
| C10 | The **"Online payments" switch** on the card screen | Hide it for now. Anchor documents no such control; a switch that does nothing would mislead users. It comes back if Anchor adds the control (question A4). |
| C11 | **"Night Shield also protects card payments"** and the large amount check on card payments | Remove that line from the card screen. We cannot stop a card payment as it happens (Anchor has no live approve or decline hook, question A5). Night Shield still protects adding money to the card. |
| C12 | **1% cashback** on card payments | Off at launch. There is no known source of money for it (Anchor shares no card revenue that we know of). The Cards and Earn screens drop the 1% until Anchor answers question A3. |
| C13 | **Change PIN** button | Hide it. Anchor documents no way to set or change a card PIN. The card PIN is shown together with the number (C7). |
| C14 | **Problems with a card payment** (wrong charge, not received, fraud) | An in-app "Report a problem" on each card payment opens a case for our support team, who take it to Anchor. No automatic refunds by us. We freeze the card at once on any fraud report. |
| C15 | What happens to the card when compliance **restricts or suspends** someone, or the account is closed or deleted? | Restrict or suspend: the card is frozen at Anchor at once and the user cannot unfreeze it. Reactivate: unfrozen only if we froze it. Close or delete: money on the card goes back to the balance first, then the card is deleted at Anchor. |
| C16 | **Dollar card fallback** (only if C1 is answered "build anyway") | Not built in this plan. It needs its own short plan: show the exchange rate and the exact naira charged before adding money, Anchor's rate source and fee, and a lawyer's view on CBN rules. |

## 2. What Anchor's docs say (re-read 2026-12-10)

Docs index: <https://docs.getanchor.co/llms.txt>. The cards section has seven pages and nothing else: [cards-overview](https://docs.getanchor.co/docs/cards-overview) (updated 2026-07-28), [create-card](https://docs.getanchor.co/docs/create-card) (2026-09-18), [card-transfers](https://docs.getanchor.co/docs/card-transfers) (2026-07-25), [manage-cards](https://docs.getanchor.co/docs/manage-cards) (2026-09-18), [card-payments](https://docs.getanchor.co/docs/card-payments) (2026-07-27), [card-payments-2](https://docs.getanchor.co/docs/card-payments-2) (2026-09-18), [card-payment-events](https://docs.getanchor.co/docs/card-payment-events) (2026-09-18). There is **no page** for a card programme, fees, limits or controls, disputes, or a card sandbox. "Not documented" below means those pages and the general pages linked are silent.

| Question | What the docs say | Source |
|---|---|---|
| **Naira or USD** | The create response shows `"currency": "USD"`; the card transfer examples use `"currency": "USD"` (one unfunding example says `sourceCurrency: "NGN"`). The create request has no currency field: the currency comes from the product. Example `productName` is `VIRTUAL_PREPAID_TEST` with "replace with your configured product". Card types: debit, credit, prepaid. **Virtual only.** Scheme (Verve, Mastercard, Visa): not documented; the 2026 press describes "Cards 2.0" as USD virtual Mastercard. Naira cards: **not documented**. | [create-card](https://docs.getanchor.co/docs/create-card), [card-transfers](https://docs.getanchor.co/docs/card-transfers), [cards-overview](https://docs.getanchor.co/docs/cards-overview), feasibility note 2 |
| **How a card is funded** | `POST /api/v1/card-transfers`. Fund: `data.type: CardTransfer`, attributes `amount, reference, currency, metadata`, `relationships.source` a `DepositAccount`, `relationships.destination` the `Card`. Unfund: attributes `amount, customerReference, description`, source the `Card`, destination a `DepositAccount`. Status `Pending`, then `Completed` or `Failed`; "do not treat pending as completed". The overview says a debit card spends "directly from a linked account balance", but only the prepaid flow is documented. Amount units for card transfers: **not documented**. | [card-transfers](https://docs.getanchor.co/docs/card-transfers), [cards-overview](https://docs.getanchor.co/docs/cards-overview) |
| **Fees** | No card fee schedule (issuance, monthly, transaction, FX, funding). Fees are agreed on the pre go live call and billed to the Master account or passed to customers; the Master account is debited automatically "for disputes and fees". The custom fee API charges a `DepositAccount` into our REVENUE account and does not mention cards. | [going-live](https://docs.getanchor.co/docs/going-live), [overview-2](https://docs.getanchor.co/docs/overview-2), [custom-fee](https://docs.getanchor.co/docs/custom-fee) |
| **Limits** | Per card, per payment, daily, funding limits, channel switches (online, ATM, POS) and merchant category blocks: **not documented**. The only category code is `merchant.categoryCode` on a payment record. | [card-payments](https://docs.getanchor.co/docs/card-payments) |
| **Freeze and terminate** | Freeze `POST /api/v1/cards/:cardId/freeze` returns `cardStatus: "INACTIVE"`; a frozen card cannot make new payments. Unfreeze `POST /api/v1/cards/:cardId/unfreeze` returns `cardStatus: "ACTIVE"`, and "not every frozen card is eligible", so check the response. Cancel: a bare `DEL /api/v1/cards/:cardId` row ("Cancel Card"), no response or rules. Fetch `GET /api/v1/cards/:cardId`; update changes the description only. A new card is `PENDING`, then `ACTIVE` after `card.created`. List cards: **not documented**. | [manage-cards](https://docs.getanchor.co/docs/manage-cards), [create-card](https://docs.getanchor.co/docs/create-card) |
| **Disputes and chargebacks** | **Not documented** for cards: no API, no process, no deadlines, no statement of who bears the loss. Generic only: the Master account may be debited for disputes. | [overview-2](https://docs.getanchor.co/docs/overview-2) |
| **Webhooks** | `card.created` (needs "Support Included" to carry card details); `cardTransfer.created`, `.completed`, `.failed` (with `failureReason`); `cardPayment.authorized`, `.declined`, `.canceled`, `.settled`, `.refunded`, `.adjusted`. `cardPayment.reversed` is implied by a `REVERSED` status on one page but missing from the event table; `refundRequested` is not emitted. No `card.frozen` or `card.terminated`. The master event list names **no** card events. Payload: `data.relationships.<resource>.data{id,type}`, `included` only with Support Included. **No live approve or decline hook**: `cardPayment.authorized` arrives after the fact. Events kept 30 days; sandbox and live subscriptions are separate. | [create-card](https://docs.getanchor.co/docs/create-card), [card-transfers](https://docs.getanchor.co/docs/card-transfers), [card-payment-events](https://docs.getanchor.co/docs/card-payment-events), [card-payments-2](https://docs.getanchor.co/docs/card-payments-2), [event-types-1](https://docs.getanchor.co/docs/event-types-1), [webhooks-overview](https://docs.getanchor.co/docs/webhooks-overview) |
| **Sandbox** | Card sandbox: **not documented**. Cards need the product enabled by a Card Account Manager or Anchor support, and an API key with "the necessary card permission" (names not documented). `VIRTUAL_PREPAID_TEST` appears only as an example, not as a sandbox product. Keys are per environment. | [cards-overview](https://docs.getanchor.co/docs/cards-overview), [developers](https://docs.getanchor.co/docs/developers), [going-live](https://docs.getanchor.co/docs/going-live) |
| Other facts we rely on | KYC (or KYB) must be complete before issuing. Reveal: `POST /api/v1/cards/:id/reveal-token` (on `api.getanchor.co`, returns a JWT, `expiresAt`, `expiresInSeconds` 300), then `GET /api/v1/cards/details` on `apiv2.getanchor.co` with `Authorization: Bearer <token>` returns `pan, cvv, expiryMonth, expiryYear, pin`; never persist or reuse the token. Set or change PIN: **not documented**. Card payment statuses `AUTHORIZED, SETTLED, VOIDED, REVERSED, REFUND_REQUESTED, REFUNDED, DECLINED`; amounts are integer minor units ("10000 means USD 100.00"); `declineReason` when present. | [create-card](https://docs.getanchor.co/docs/create-card), [card-payments-2](https://docs.getanchor.co/docs/card-payments-2) |

**Doc inconsistencies to code defensively against:** `DEL` instead of `DELETE`; create says 201 but the example is 200; `status` on create versus `cardStatus` on manage; three hosts (`api`, `apiv2`, `api.sandbox`); card transfer examples with a funding labelled "Unfunding" and amounts that differ from the request; customer type `Customer` versus `IndividualCustomer`. The client accepts both spellings and both codes, and the sandbox probe (Task C11) settles each one.

### 2.1 Questions for Anchor (Adebayo sends these; the cards part of AML question Q17)

The AML plan's **Q17** already asks whether betting funding, escrow, **virtual cards** and savings pockets are allowed on our account and with what extra controls. These are the card details behind it. A1 and A2 block going live; the build of our side does not wait.

| # | Ask Anchor | Blocks |
|---|---|---|
| A1 | Do you issue **naira** virtual cards on the API today (Verve, Mastercard or Visa), or only USD Mastercard (Cards 2.0)? Which `productName`, BIN and programme would we get? | C1, going live |
| A2 | Is there a **card sandbox** we can use now? Which product name, and which API key permission? | Live captures (Task C11) |
| A3 | **Fees** to us: issuance, monthly, per payment, FX, funding and unfunding, disputes. Any interchange or revenue share to us (for C12)? Does the custom fee API work on cards? | C5, C12 |
| A4 | **Controls**: per card or monthly limits, channel switches (online, ATM, POS), merchant category blocks (betting, crypto, cash like). Which exist or are planned? | C6, C10 |
| A5 | Is there, or will there be, a **live authorisation hook** (approve or decline each payment in real time)? | C11 |
| A6 | Units of `amount` on `card-transfers` (kobo or naira, cents or dollars) and the exact `cardStatus` values, including after cancel. | Task C1 |
| A7 | Is the card for our product **prefunded** (own balance) or **linked debit** (spends the deposit account)? If linked debit, does it honour a freeze on the deposit account? | C2 |
| A8 | May our **app call the reveal host directly** with a reveal token we mint server side? Is the `pin` in `CardDetails` the card PIN, and can a user set or change it? | C7, C13 |
| A9 | **Disputes and chargebacks**: process, deadlines, evidence, who bears the loss, how we are told when the Master account is debited (with which reference). | C14 |
| A10 | Which **KYC level** is required for a card, and do cards work for cross border online merchants (Netflix, Spotify) on a naira card? | C3, the card screen copy |
| A11 | Cancel: must the card balance be zero first, and what happens to money left on a cancelled card? | Task C6 |

## 3. Scope

**In:** one virtual card per eligible user; create with fee; reveal number, expiry, CVV and PIN through the app (C7); freeze and unfreeze by the user; add money to the card and move it back; "spent this month" and the card payments list; report a problem on a payment; compliance freeze wired to user access states (the AML plan follow-up); card cleanup on account close and deletion; admin read and freeze; daily reconciliation of card balances; feature flag and app version gate; staging proof and FE guide.

**Out (this plan):** physical cards; dollar cards and FX (C16); a second card; change PIN (C13); channel switches (C10); live payment decisions, Night Shield on card payments, merchant category blocks (C11, A4, A5); cashback on card payments (C12); automatic refunds or chargeback filing by us (C14); business cards.

## 4. Design

### 4.1 Card states

| Our state | Anchor | User sees | Allowed actions |
|---|---|---|---|
| `creating` | create call in flight or answered `PENDING` | "Creating your card" | none (poll) |
| `active` | `ACTIVE` | the card | reveal, freeze, add money, move back, report |
| `frozen` | `INACTIVE` (frozen by the user) | "Frozen" badge | unfreeze, move back, report |
| `compliance_frozen` | `INACTIVE` (frozen by us for C15) | the neutral line in 4.8 | none by the user; move back only by an approved admin action |
| `terminating` | unfunding then cancel in flight | "Closing your card" | none |
| `terminated` | cancelled | card gone; payments list kept | none |
| `failed` | create refused or never activated | "We could not create your card. Your ₦1,000 has been returned." | create again |

A freeze by the user and a compliance freeze are two columns (`user_frozen_at`, `compliance_frozen_at`), not one state flag, so lifting one never lifts the other (Review Focus 3). Anchor is unfrozen only when neither is set.

### 4.2 Data model (migration `YYYYMMDDNNNN_virtual_cards.py`)

- `cards`: `id uuid pk`, `user_id fk unique where status not in (terminated, failed)` (partial unique index, C4), `anchor_card_id text unique null`, `anchor_customer_id`, `deposit_account_id`, `product_name`, `currency char(3)`, `brand text null`, `last4 char(4) null`, `masked_pan text null`, `status` enum (4.1), `user_frozen_at`, `compliance_frozen_at`, `compliance_freeze_error text null`, `fee_transaction_id fk transactions`, `balance_cached numeric(14,2)`, `balance_checked_at`, `created_at`, `activated_at`, `terminated_at`. No PAN, CVV, expiry or PIN column, ever (a test inspects the model).
- `card_transfers` (the outbox, same shape and claim rules as `anchor_book_transfers`): `id`, `card_id`, `user_id`, `direction fund|unfund`, `amount numeric(14,2)`, `reference text unique` (our idempotency reference sent to Anchor), `anchor_transfer_id text unique null`, `transaction_id fk`, `status pending|submitted|completed|failed`, `failure_reason`, `attempts`, `next_attempt_at`, `last_error`, timestamps.
- `card_payments`: `id`, `card_id`, `anchor_payment_id text unique`, `status` (Anchor's seven), `currency`, `amount_authorized`, `amount_settled`, `amount_refunded`, `amount_reversed` (naira `numeric(14,2)`, converted from minor units once), `merchant_name`, `merchant_category_code`, `merchant_country`, `decline_reason`, `transaction_date`, `last_event`, timestamps. Read model only; never moves wallet money.
- `card_payment_reports`: `id`, `card_payment_id`, `user_id`, `reason enum(not_recognised, not_received, wrong_amount, charged_twice, other)`, `note`, `status open|with_anchor|resolved|rejected`, `resolution_note`, `admin_id`, timestamps.
- `transactions` gets four types: `card_fee`, `card_fee_refund`, `card_funding`, `card_unfunding`. `card_funding` joins `outbound_limit_service.COUNTED_TYPES` (C8). Card payments are **not** `transactions` rows (they do not move the wallet).
- Settings (bounded, changed through the AML approval flow): `cards_enabled` (bool, staging only at first), `card_creation_fee` (₦1,000), `card_monthly_funding_limit` (₦200,000), `card_min_tier` (`tier_2`), `card_product_name` (from Anchor), `card_min_funding` (₦100).

### 4.3 Money paths (ledger and Anchor calls)

All four run inside the user's money lock (`AnchorMoneyService.money_lock(user_id)`), after `raise_if_spend_locked` and the access state check, so they serialise with P2P, bills and bank transfers.

**1. Create card (with fee).**
1. Checks: `cards_enabled`, tier ≥ `card_min_tier` (C3), Anchor wallet, no live card (C4), PIN verified, `available_balance ≥ fee` (`available_balance` is the AML Task 6b helper: balance minus holds, minus pockets once the pockets plan lands).
2. `card_fee` transaction `pending`, then the existing purchase debit: `AnchorMoneyService.debit_for_purchase(tx)` (book transfer user deposit account to Master, mirror debited only on `COMPLETED`). Not a counted type (C8 counts funding only).
3. On fee `COMPLETED`: `cards` row `creating`, then `POST /api/v1/cards` with `productName = card_product_name`, the customer and the deposit account relationship, `description = "tb:<card uuid>"` (our id, no personal data).
4. `ACTIVE` now or after `card.created` (confirmed by `GET /cards/:id`): store `anchor_card_id`, `last4`, `masked_pan`, `currency`, `activated_at`; notify.
5. Refused (4xx) or still not active after 30 minutes (beat sweeper): `failed`, then `card_fee_refund` = book transfer Master to user (the existing refund path, `refund_router.credit_refund`), exactly once, keyed by the card id (Review Focus 4). A 5xx or timeout on create is retried by the sweeper with a GET by description first, so a create that really happened is found, not repeated.

**2. Add money to card (fund).**
1. Checks: card `active` (not frozen), amount ≥ `card_min_funding`, `available_balance ≥ amount`, `OutboundLimitService.check` (daily total, C8), monthly card limit (sum of `card_funding` this calendar month, Lagos time, C6), tier balance limit on wallet plus card (C9, a check that never blocks moving money back), then `TransactionGate.enforce(rail="card_funding", counterparty_key="card:<card uuid>")` (the AML checkpoint: admin holds, the user's Night Shield and Large amount check, AML hold rules).
2. `card_funding` transaction `pending` plus a `card_transfers` row `pending` in one database transaction; commit.
3. `POST /api/v1/card-transfers` (source the deposit account, destination the card, our `reference`). Row `submitted`.
4. `cardTransfer.completed` webhook or the sweeper's GET says `COMPLETED`: lock the row and the wallet, debit the mirror **once** (`WalletService.debit(idempotency_key="card_transfer:<row id>")`), transaction `success`, card `balance_cached` refreshed by `GET /cards/:id`. `FAILED`: transaction `failed`, nothing debited, user told "We could not add money to your card. Nothing left your balance."
5. Unknown outcome (timeout): treated as in flight; the money lock's in-flight check (`_p2p_in_flight` pattern) counts it so the same money cannot be spent twice; the sweeper resolves it by reference.

**3. Move money back to balance (unfund).**
1. Checks: card `active` or `frozen` (a user freeze does not trap money), amount ≤ card available balance from a fresh `GET /cards/:id`. Not counted against any limit. No gate (money comes home). A `compliance_frozen` card cannot be emptied by the user (C15); an admin with `funds.hold` can, through an approval.
2. `card_unfunding` transaction plus `card_transfers` row, then `POST /api/v1/card-transfers` (source card, destination deposit account).
3. On `COMPLETED`: credit the mirror once (`OverCapPolicy.LOCK`: it is the user's own money coming back, so it is never refused; if it pushes the wallet over the tier cap the existing over cap lock applies). On `FAILED`: nothing moves.

**4. Card payments.** `cardPayment.*` events are confirmed with `GET /card-payments/:id` and upserted into `card_payments` by `anchor_payment_id`; `balance_cached` is refreshed. No wallet movement. "Spent this month" = settled amounts minus refunds and reversals this calendar month, plus authorised but unsettled amounts.

**5. Terminate (account close or deletion, C15).** Card `terminating`, unfund the full available balance (path 3; skipped if zero), then `DEL /api/v1/cards/:id` (the client sends `DELETE`, the doc's `DEL` is read as a typo; the probe in C11 confirms), then `terminated`. Money still authorised but not settled stays on the card until Anchor settles or voids it; the sweeper retries the unfund daily for 30 days, then alerts ops.

**6. Reconcile (daily beat job).** For each live card: Anchor `balance.available` against `sum(completed fund) - sum(completed unfund) - settled spend + refunds`. Any difference over ₦1 raises an ops alert with ids only. Also alerts on any Master account debit with no matching record (the AML plan's Q15 alert covers dispute debits).

### 4.4 Endpoints

All under `/api/v1`, user auth, return 403 `FEATURE_DISABLED` while `cards_enabled` is off, and 426 from the existing app version gate for builds without the cards screens.

| Method and path | Body | Answer |
|---|---|---|
| `GET /cards` | none | `{eligible, reasons[], fee, monthly_limit, card | null}` (the empty state needs eligibility and the fee) |
| `POST /cards` | `{pin}`, `Idempotency-Key` header | 202 with the card in `creating` |
| `GET /cards/{id}` | none | the card: `status, frozen_by_user, last4, masked_pan, currency, balance, spent_this_month, monthly_limit, monthly_funding_left` |
| `POST /cards/{id}/freeze` and `/unfreeze` | none | the card. Unfreeze of a compliance freeze: 423 `CARD_UNAVAILABLE` |
| `POST /cards/{id}/reveal` | `{pin}` or a biometric assertion | `{reveal_token, expires_at, details_url}`; the app calls Anchor directly (C7) |
| `POST /cards/{id}/fund` | `{amount, pin}`, `Idempotency-Key` | 202 with the transaction; the existing step up (428) and review (423) answers from the gate apply |
| `POST /cards/{id}/unfund` | `{amount}`, `Idempotency-Key` | 202 with the transaction |
| `GET /cards/{id}/payments?cursor=` | none | the card payments list |
| `POST /cards/{id}/payments/{payment_id}/report` | `{reason, note?}` | 201 with the report; `not_recognised` also freezes the card (C14) |
| `DELETE /cards/{id}` | `{pin}` | 202; the card goes through terminate (not shown in the handoff; kept for account deletion and a later "Delete card" button) |
| Admin: `GET /admin/users/{id}/cards`, `POST /admin/cards/{id}/compliance-freeze` and `/compliance-unfreeze`, `POST /admin/cards/{id}/unfund`, `GET/PATCH /admin/card-payment-reports` | reason required | new permissions `cards.read` (support, compliance, super admin), `cards.freeze` (compliance, super admin), `funds.hold` plus approval for the admin unfund; every write audited (AML Task 1) |
| Webhook | `card.created`, `cardTransfer.*`, `cardPayment.*` | routed by `anchor_events.py`; stored in `webhook_events` for replay safety |

Errors the app must handle (exact codes fixed by the captures): 403 `CARD_NOT_ELIGIBLE` (`reasons`: `tier`, `wallet_not_anchor`, `account_restricted`), 409 `CARD_EXISTS`, 422 `INSUFFICIENT_BALANCE`, 422 `CARD_MONTHLY_LIMIT`, 422 `LIMIT_EXCEEDED` (daily, existing), 422 `BALANCE_LIMIT` (C9), 423 `CARD_UNAVAILABLE`, 423 `ACCOUNT_RESTRICTED` (existing), 428 `STEP_UP_REQUIRED` and 423 `TRANSFER_UNDER_REVIEW` (gate, existing), 409 `CARD_NOT_ACTIVE`, 503 `CARD_PROVIDER_UNAVAILABLE`.

### 4.5 AML hooks (the AML plan follow-up "card freeze wiring")

- **Converge, like `anchor_freeze_service`.** A new `CardFreezeService.converge(user_id)` runs after every access state change commits and in the daily reconcile: `restricted`, `suspended` or `closed` sets `compliance_frozen_at` and calls Anchor freeze; `active` lifts **only** a freeze we placed for compliance and only if the user has not also frozen it. Failures never undo the restriction: stored on the row, ops alerted, retried by the reconcile.
- **Gate and facts.** Card funding is a new rail `card_funding` in the transaction gate and the `transaction_facts` table (direction out, counterparty `card:<uuid>`), so AML rules see it like any send. Unfunding is a fact with direction in.
- **New rules for the monitoring engine** (seeded as alert only, thresholds as settings, added by AML Task 7's rule registry): rapid fund then spend cycles (three or more fundings and full spends within 24 hours); funding right after a large inbound credit from a new counterparty (mule pattern); card spend at high risk merchant categories (gambling 7995, crypto and quasi cash 6051, money transfer 4829) from settled `card_payments`; repeated declines (card testing).
- **Account close and deletion.** `account_deletion_service` calls terminate (4.3 path 5) before it finishes; deletion refuses while a card is `terminating` with money still on it.
- **Tipping off.** The card screen for a compliance freeze shows only the neutral line in 4.8; admin card screens show the reason only to compliance.

### 4.6 Mobile screens (handoff Cards tab, with decisions applied)

| Handoff element | Built as |
|---|---|
| Empty state: card preview, "Get a virtual card", "Seconds to create", "1 tap to freeze", "1%" | Kept, but the "1% cashback" tile is replaced (C12) and the line "It spends straight from your balance" changes (C2, copy 4.8). Not eligible: the button is replaced by the reason and a "Upgrade your account" link (C3). |
| One time fee ₦1,000, "You need at least ₦1,000 in your balance" | Kept; the check uses `available_balance`. |
| Create my card, PIN sheet | Kept; then a "Creating your card" state and polling `GET /cards/{id}` every 3 seconds for up to 60 seconds, then every 30 seconds. |
| Card face with Show, Freeze, PIN, Copy | Show and PIN reveal through C7 (PIN or biometric first, hidden again after 60 seconds or when the app goes to the background); Copy copies the number while shown; "Change PIN" hidden (C13). |
| Spent this month, Limit ₦200,000 | Kept; the bar shows funding used against the monthly limit, the figure shows spend (C6). |
| Online payments switch | Hidden (C10). |
| Night Shield also protects card payments | Removed (C11). |
| Card payments list, empty "Your card payments will show here" | Kept; each row opens a detail with "Report a problem" (C14). |
| Not in the handoff, added | "Add money" and "Move to balance" on the card (C2); card balance on the card face; a frozen by compliance state; a failed creation state; a "Creating your card" state. |

### 4.7 Fees summary

| Fee | Who pays whom | Default |
|---|---|---|
| Creation | user to Timpbills Master | ₦1,000 once (C5), refunded if no card |
| Monthly, funding, unfunding | none | ₦0 |
| Anchor's own card fees | Timpbills (billed to Master) | unknown, question A3 |
| FX | n/a for a naira card | C16 if ever USD |

### 4.8 Proposed copy (no dashes)

- Empty state: "Pay for Netflix, Spotify and online shopping. Add money from your balance whenever you need it."
- Fund sheet title "Add money to card"; helper "You can add up to {left} more this month."
- Unfund: "Move to balance"; success "₦{amount} is back in your balance."
- Compliance freeze: "Your card is not available right now. Please contact support."
- Failed create: "We could not create your card. Your ₦1,000 has been returned."
- Fund failed: "We could not add money to your card. Nothing left your balance."
- Report sent: "Thanks. Our team will look into this and get back to you."

## 5. File structure (new and changed)

| Kind | Files |
|---|---|
| Integration | `app/integrations/anchor/cards.py` (`AnchorCardClient` protocol and the real client), `app/integrations/anchor/fake.py` (fake card product with scripted outcomes), `schemas.py` (card, card transfer, card payment, reveal token) |
| Models | `app/db/models/card.py`, `card_transfer.py`, `card_payment.py`, `card_payment_report.py`; `_enums.py` (card status, transaction types) |
| Services | `card_service.py` (create, fund, unfund, terminate), `card_events.py` (webhook handlers), `card_freeze_service.py` (converge), `card_reconcile_service.py`; changed `outbound_limit_service.py` (counted type), `account_deletion_service.py`, `user_access` change hooks, `anchor_events.py` (routing), `refund_router.py` (fee refund), `spend_categories.py` and `statement_service.py` (new types) |
| API | `app/api/v1/endpoints/cards.py`, admin routes in the admin router, webhook routing |
| Workers | `app/workers/tasks/card_tasks.py` (create sweeper, transfer sweeper, reconcile, terminate retries) |
| Tests | `tests/integrations/anchor/test_cards_client.py`, `tests/services/test_card_service.py`, `test_card_events.py`, `test_card_freeze_service.py`, `test_card_reconcile_service.py`, `tests/api/test_cards.py`, `tests/api/test_admin_cards.py` |
| Scripts | `scripts/probe_anchor_cards.py` (sandbox probe, prints statuses and ids only, never card details) |

## 6. Tasks (ordered, small PRs)

| Task | Branch | Size | Opus review |
|---|---|---|---|
| C0 Send questions A1 to A11 (Adebayo, not code) | none | n/a | n/a |
| C1 Card client and fake | `feature/cards-anchor-client` | M | no |
| C2 Models, migration, settings, flag | `feature/cards-models` | M | no |
| C3 Create card with fee | `feature/cards-create` | L | **yes** (money, refund once) |
| C4 Fund and unfund outbox, webhooks, sweeper | `feature/cards-funding` | L | **yes** (money, locks, mirror) |
| C5 Card payments, summary, reconcile | `feature/cards-payments` | M | no |
| C6 Freeze, compliance converge, terminate | `feature/cards-freeze-aml` | M | **yes** (AML, permissions) |
| C7 Reveal token | `feature/cards-reveal` | M | **yes** (card secrets) |
| C8 Reports and admin routes | `feature/cards-admin` | M | **yes** (permissions) |
| C9 Mobile screens | `timpbills` `feature/cards-screens` | L | no (routine review) |
| C10 SOP, FE guide shell from fake, flag on staging | `docs/cards-guide` | S | no |
| C11 Sandbox proof and live captures (after A2) | `docs/cards-sandbox-proof` | M | no |

### Task C1: Card client and fake (size M)

**Files:** Create `app/integrations/anchor/cards.py`; Modify `fake.py`, `schemas.py`, `factory.py`; Test `tests/integrations/anchor/test_cards_client.py`.

**Interfaces:** `create_card(customer_id, deposit_account_id, product_name, description) -> AnchorCard`; `get_card(card_id) -> AnchorCard`; `find_card_by_description(customer_id, description) -> AnchorCard | None` (list endpoint not documented: falls back to our stored id, question A6); `freeze_card`, `unfreeze_card -> AnchorCard`; `cancel_card(card_id) -> None`; `create_reveal_token(card_id) -> RevealToken(token, expires_at)`; `create_card_transfer(direction, card_id, deposit_account_id, amount_kobo, reference) -> CardTransferResult`; `get_card_transfer(id)`, `get_card_transfer_by_reference(reference)`; `get_card_payment(id) -> CardPayment`; `list_card_payments(card_id, size)`.

- [ ] Tests: `test_create_accepts_200_and_201`, `test_status_and_cardStatus_both_parsed`, `test_cancel_sends_delete`, `test_pending_transfer_not_completed`, `test_amount_units_pinned` (one place converts), `test_reveal_token_never_logged` (caplog), `test_fake_scripts_fail_and_timeout`.
- [ ] Implement with the existing `_request` and retry rules; hosts from settings (`ANCHOR_BASE_URL`, `ANCHOR_CARDS_BASE_URL`), never hard coded.

### Task C2: Models, migration, settings, flag (size M)

- [ ] Tables and enums from 4.2; partial unique index for one live card; settings rows with bounds in `setting_bounds.py`.
- [ ] Tests: `test_card_model_has_no_secret_columns`, `test_one_live_card_per_user`, `test_card_funding_is_counted_type`, migration round trip on a scratch Postgres.

### Task C3: Create card with fee (size L, Opus)

- [ ] Tests: `test_create_requires_tier2_anchor_wallet_and_flag`, `test_create_debits_fee_then_calls_anchor`, `test_create_refused_refunds_fee_once`, `test_create_timeout_found_by_description_not_duplicated`, `test_never_active_after_30_minutes_refunds_fee`, `test_fee_not_refunded_when_card_active`, `test_create_uses_available_balance_not_balance`, `test_restricted_user_cannot_create`, `test_idempotent_create_same_key`.
- [ ] Implement 4.3 path 1 and the create sweeper.

### Task C4: Fund and unfund (size L, Opus)

- [ ] Tests (**Review Focus 1, 2**): `test_fund_debits_mirror_only_on_completed`, `test_replayed_completed_event_debits_once`, `test_failed_fund_moves_nothing`, `test_fund_counts_toward_daily_limit`, `test_fund_respects_monthly_card_limit`, `test_fund_respects_holds_and_pockets`, `test_fund_respects_wallet_plus_card_tier_cap`, `test_fund_goes_through_gate_step_up_and_hold`, `test_concurrent_fund_and_p2p_cannot_overspend`, `test_unfund_credits_once_never_refused_over_cap`, `test_unfund_allowed_when_user_frozen`, `test_unfund_refused_when_compliance_frozen`, `test_unknown_outcome_resolved_by_reference`.
- [ ] Implement 4.3 paths 2 and 3, webhook handlers for `cardTransfer.*`, the transfer sweeper, facts rows.

### Task C5: Card payments, summary, reconcile (size M)

- [ ] Tests: `test_payment_event_confirmed_by_get`, `test_payment_upsert_by_anchor_id`, `test_minor_units_converted_once`, `test_spent_this_month_counts_refunds_and_reversals`, `test_reconcile_alerts_on_drift_with_ids_only`, `test_payment_events_never_touch_wallet`.
- [ ] Implement path 4, the summary, the reconcile beat job.

### Task C6: Freeze, compliance converge, terminate (size M, Opus)

- [ ] Tests (**Review Focus 3**): `test_user_freeze_and_unfreeze`, `test_user_cannot_lift_compliance_freeze`, `test_reactivate_lifts_only_our_compliance_freeze`, `test_reactivate_keeps_user_freeze`, `test_restrict_and_suspend_freeze_card`, `test_freeze_failure_does_not_undo_restriction`, `test_unfreeze_not_eligible_reported`, `test_terminate_unfunds_then_cancels`, `test_account_deletion_terminates_card`, `test_customer_text_has_no_aml_words`.
- [ ] Implement `CardFreezeService.converge`, hook it next to `anchor_freeze_service.converge`, path 5, deletion hook.

### Task C7: Reveal token (size M, Opus)

- [ ] Tests (**Review Focus 5**): `test_reveal_requires_fresh_pin_or_biometric`, `test_reveal_only_own_active_card`, `test_reveal_token_not_stored_or_logged`, `test_reveal_rate_limited` (5 per hour), `test_frozen_card_cannot_reveal`, `test_details_url_from_settings`.
- [ ] Implement; the answer carries `Cache-Control: no-store`.

### Task C8: Reports and admin routes (size M, Opus)

- [ ] Tests: `test_report_not_recognised_freezes_card`, `test_every_admin_card_route_has_permission` (the AML route sweep covers it), `test_admin_unfund_needs_approval`, `test_admin_writes_audited`, `test_support_role_cannot_see_compliance_reason`.

### Task C9: Mobile screens (timpbills, size L)

Screens and states from 4.6, copy from 4.8, the feature flag from `GET /cards`, the version gate. Card details only ever in memory, never in logs, crash reports or screenshots (secure flag on the card screen).

### Task C10: SOP, FE guide shell, flag on staging (size S)

SOP `docs/sop/2026-12-xx-virtual-cards.md`. FE guide `docs/fe-integration-guide-cards.md` with our own endpoints captured live on staging against the fake card client; every Anchor dependent state labelled "not verified live: fake client, waiting for Anchor sandbox (A2)".

### Task C11: Sandbox proof and live captures (size M, after A2)

Run `scripts/probe_anchor_cards.py` once on the sandbox: create, wait for active, fund ₦100, freeze, unfreeze, reveal token (status only, details never printed), unfund, cancel. Settle every doc inconsistency in section 2, update the client, replace every "not verified live" label in the FE guide with real captures (card numbers redacted to last4).

### Build order and parallelism

```
C1 -> C2 -> C3 -> C4 -> C5
            C2 -> C6 (needs AML Task 5b merged) -> C8
            C2 -> C7
C9 mobile after C3 and C4 are on staging; C10 after C5; C11 when Anchor answers A2
```

Two builders at most: A on C1 to C5 (the money spine), B on C6, C7, C8 once C2 is merged. Mobile C9 starts when C4 is on staging.

## 7. Test and capture plan

| Layer | What proves it |
|---|---|
| Unit and service | The test names in each task, all against `fake.py` (scripted completed, failed, timeout, replay). |
| Concurrency | `test_concurrent_fund_and_p2p_cannot_overspend` and the replay tests on Postgres (the money lock and row locks). |
| Migration | One head, upgrade, downgrade, upgrade on a scratch Postgres, container removed. |
| Staging, fake client | The cards journey end to end on staging with `cards_enabled` on and the fake card client selected by setting: create, fail and refund, fund, step up, unfund, freeze, compliance freeze, report, terminate. Captures to `docs/captures/cards/` and the FE guide. |
| Staging, Anchor sandbox | Task C11 when A2 is answered. |
| CI | Full suite, e2e and scans run in CI only. |

## 8. What is still unknown

Everything in section 2.1. The ones that change the build, not just the copy: A1 (naira at all), A7 (prefunded or linked debit: a linked debit card would bypass holds and pockets, and C2 would need reopening), A6 (units and statuses), A8 (direct reveal), A11 (cancel with money on the card). The AML plan's Q17 (are cards allowed on our account at all) sits above all of them.

## 9. Rollout and rollback

Staging only, behind `cards_enabled` and the app version gate. Production needs Anchor's naira product (A1), Adebayo's go, the AML Task 5b converge live, and a funded Master account for Anchor's card fees. Rollback: switch `cards_enabled` off (existing cards stay visible and can still be frozen and emptied; creation and funding stop), revert the PRs, migration downgrade only after every card is terminated.

## 10. Self-review

- **Brief coverage:** naira or USD, funding, fees, limits, freeze and terminate, disputes, webhooks and sandbox in section 2 with links; scope 3; decisions 1; data model 4.2; endpoints 4.4; money paths 4.3; AML hooks 4.5; tasks 6 with sizes and Opus flags; tests 7; unknowns 2.1 and 8; Q17 noted in 2.1 and 8.
- **Consistency:** `available_balance`, `TransactionGate.enforce`, `money_lock`, `debit_for_purchase`, `OverCapPolicy.LOCK`, `converge` match the names in the AML plan and develop.
- **Proportion:** task bodies carry interfaces, test names and decisions; code is the builders'.
