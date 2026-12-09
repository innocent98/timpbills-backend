# Anchor virtual cards and savings pockets: what the API supports today

Research notes, not a plan. Read-only study of Anchor's public docs on 2026-12-09 (no API call, no key). Sources and per-claim URLs: `/Users/adebayovictor/Library/Application Support/Claude-Work/side-session-notes/local_bafccc90-f5e3-489f-836a-e1f4d3da6be1/anchor-cards-savings-research.md`. The docs were read through a summarising fetcher, so re-check field names on the live pages before coding. "Not documented" means the pages read are silent.

## 1. Short answer

| Product | Does the API support it? | Can we build on staging now? |
|---|---|---|
| **Virtual naira card** | A cards API exists (`POST /api/v1/cards`, freeze, unfreeze, cancel, reveal PAN, fund by `card-transfers`). **Every example and the 2026 press are USD Mastercard.** Naira (Verve or other) appears only on Anchor's marketing page, not in the docs. | **No, not for real.** Cards need Anchor to enable a product on our programme, and card sandbox access is not documented. We can build our side against a fake client (our usual `fake.py` pattern) but cannot prove it against Anchor. |
| **Savings pockets** | **No savings product with interest, lock or goal in the API.** Deposit accounts have a `SAVINGS` label only. Sub-accounts exist but only under Anchor's FBO root, **Live only, enabled by Anchor's implementation team**, and we own the reconciliation. Several deposit accounts per customer is not documented. | **Yes**, if pockets are our own ledger (earmarks) on top of the one Anchor account each user already has. |

## 2. Cards in detail

**What the docs show**
- Create: `POST /api/v1/cards`, `productName` must be a card product Anchor enabled for us (example `VIRTUAL_PREPAID_TEST`), `customer` relationship, optional `account`. The card starts `PENDING`.
- Manage: `GET /cards/:id`, update description, `POST /cards/:id/freeze` and `/unfreeze`, delete (written `DEL`), reveal PAN, CVV, expiry and PIN with a 5-minute token (`POST /cards/:id/reveal-token`, then `GET /cards/details`, a different host).
- **Funding model is prefunded.** A card has its own `balance` (`pending, available, hold, ledger`). We move money with `POST /api/v1/card-transfers` from a `DepositAccount` to the `Card` and back (events `cardTransfer.created/completed/failed`). It is not a swipe-by-swipe debit of the user's account.
- Payments: `GET /card-payments`; statuses authorized, settled, voided, reversed, refund requested, refunded, declined; events `cardPayment.authorized/declined/canceled/settled/refunded/adjusted`, and `card.created`. The master event list does not list any card event, so expect doc drift.

**Not documented (ask Anchor):** naira card currency and scheme, KYC tier needed, fees (issue, monthly, transaction, FX), per-card limits, set or change PIN, 3DS, ATM, physical cards, list cards, a real-time approve or decline hook, disputes and chargebacks, sandbox availability, API permission names.

**What needs Anchor to switch on:** the card product and BIN for our programme (named in `productName`), the card permission on our API key, fee configuration (agreed on the pre-go-live call), and for live a card account manager. Sandbox versus live is the first question below.

## 3. Savings in detail

- `POST /api/v1/accounts` accepts `productName` `SAVINGS` (individuals) or `CURRENT` (businesses). No interest, lock, target or yield field is documented. The "Savings and Investment" page (target savings, fixed deposits, interest) has no API docs: it reads as "contact sales".
- **Sub-accounts** (`POST /api/v1/sub-accounts`, optional own virtual NUBAN) are a ledger partition of the shared FBO account. Balances sum to the parent. Live only, needs Anchor setup, and reconciliation is ours. Not a per-user savings product.
- **Book transfers** between deposit accounts and sub-accounts, including the same user's, are supported and free inside our organisation (`POST /api/v1/transfers`, type `BookTransfer`, events `book.transfer.*`). Limits not documented.
- Account closure endpoint: not documented (an `account.closed` event exists). Per-tier limits and maximum balances: not documented.

## 4. Three ways to build pockets

| Option | How | For | Against |
|---|---|---|---|
| **A. Our own ledger (recommended)** | One Anchor account per user as today. A pocket is an earmark in our database. The spendable balance is `wallet balance minus all pocket balances`, enforced under the wallet row lock. Money never leaves the user's Anchor account. | Works on staging today. No Anchor change, no wait. Instant moves in and out, free. Easy to add goals and a lock date. | No bank-level separation (the money sits in one account). No interest from Anchor (any interest would be our own cost). Needs an accountant and counsel nod on wording ("savings pocket", not "deposit product"). |
| B. Anchor sub-accounts | Each pocket is an Anchor sub-account of the user's customer. | Real segregation at Anchor. | Live only (cannot be tested on staging), Anchor must enable it, we reconcile a shared FBO ledger. Conflicts with "nothing parked behind production". |
| C. More deposit accounts per user | Create extra `SAVINGS` accounts per customer. | Closest to a bank savings account. | Not documented that Anchor allows it. Ask first. |

**Recommended:** build A now behind a flag so the app, the limits and the AML rules are settled. Keep the pocket API small (create, deposit, withdraw, close, list) so B or C can replace the storage later without an app change.

## 5. Data model sketch

Pockets (option A):
- `savings_pockets(id, user_id, name, target_amount null, locked_until null, balance numeric(14,2), status active|closed, created_at, closed_at)`.
- `savings_pocket_entries(id, pocket_id, direction in|out, amount, transaction_id, created_at)` (append-only ledger; the pocket balance is the sum).
- New transaction types `pocket_deposit`, `pocket_withdrawal` (history rows). Invariant checked in the wallet debit path: after any spend, `wallet.balance >= sum(open pocket balances)`.
- Rules to settle: withdraw whenever (default) versus lock until a date; a closed pocket pays back to the wallet; per-pocket and total caps by KYC tier; pockets count as the user's own money for AML (no outbound limit use).

Cards:
- `cards(id, user_id, anchor_card_id unique, anchor_customer_id, status pending|active|frozen|terminated, currency, brand, last4, label, created_at, frozen_at, terminated_at)`. PAN, CVV and PIN are never stored by us.
- `card_transactions(id, card_id, anchor_payment_id unique, status, amount_authorized, amount_settled, currency, merchant_name, mcc, decline_reason, created_at)` fed by `cardPayment.*` events confirmed with `GET /card-payments/:id` (same rule as bank money: the webhook is a pointer).
- `anchor_card_transfers` outbox, same shape as phase 4's `anchor_book_transfers`: funding a card is a wallet debit plus a card transfer, unfunding the reverse; the wallet mirror changes only when Anchor says completed.
- Card-linked history rows in `transactions` (`card_funding`, `card_unfunding`, `card_spend` read-only mirror).

## 6. Risks

| Area | Risk | Control |
|---|---|---|
| **AML** | A card is a way to move money out to foreign merchants, gambling and crypto sites. Prefunded cards hide where money ends up. | Count card funding toward the shared daily outbound limit. MCC blocks (gambling, crypto, quasi-cash) if Anchor supports them. Flag rapid fund and spend loops. The AML admin work must be live first (suspend a card, freeze a user, review). |
| **Card fraud** | Stolen session shows PAN and CVV. Card testing. | Reveal behind PIN or biometric, short reveal window (Anchor's token is 5 minutes). Freeze in one tap. Daily funding and spend caps. If the app can call Anchor's reveal host directly with the token, our servers never touch the PAN (verify with Anchor; this also keeps us out of PCI scope). |
| **Chargebacks and disputes** | No dispute API documented. The Master account may be debited by Anchor for disputes and fees. | Get the dispute process and timelines in writing. Low funding caps at launch. Hold a reserve in Master. A user-facing "report a transaction" flow that opens an ops case. |
| **FX (if USD)** | A USD card means naira to dollar conversion at Anchor's rate and CBN FX rules. Our wallet shows naira. | Quote the rate before funding, show the exact naira charged, ask Anchor for the rate source and any FX fee. Counsel on CBN rules for naira-funded USD cards. |
| **Licensing** | Cards and pockets are marketed to the public under Anchor's licence arrangement. | Counsel opinion before live; staging build is not blocked by this. |
| **Pockets** | Earmarks look like deposits to a user. Wording promises (interest) we cannot keep. | No interest claims. Copy says "set aside", never "earn". Accountant sign-off on any future interest. |

## 7. Recommended build order

1. **Savings pockets, option A, on staging now.** Nothing waits on a vendor. About a backend sprint plus the mobile screens. Ship behind a flag, staging only.
2. **Send the card questions to Anchor today** (below). Their answer decides everything on cards.
3. **Cards, our side first.** While Anchor answers, build the card client interface, `fake.py`, the tables, the card-transfer outbox and the app screens against the fake on staging, the same way the Anchor phases were built. Wire the real client when Anchor enables a sandbox product.
4. If Anchor offers only USD cards, bring the FX and counsel questions back to Adebayo before building further: that is a different product from "naira cards".

This swaps the order Adebayo gave (cards, then savings) only because savings has no blocker. If he wants cards first, step 3 starts now anyway.

## 8. Questions Adebayo must ask Anchor

1. Do you issue **naira** virtual cards (Verve, Mastercard or Visa) on the API today, or only USD Mastercard (Cards 2.0)? Which `productName` values and which BIN or programme do we get?
2. Is there a **card sandbox** we can use now, and what are the API key permissions for cards?
3. Card model per product: prefunded wallet or linked debit; per-card and per-day limits; can we set or change the PIN by API; which KYC tier is required to issue a card?
4. **Fees:** issuance, monthly, per transaction, FX, funding and unfunding. Does the custom fee API apply to cards? Who pays dispute losses?
5. **Disputes and chargebacks:** process, deadlines, and is there a real-time approve or decline webhook for authorisations (needed for MCC blocks and spend rules)?
6. Can a customer hold **more than one SAVINGS deposit account**? Is there an interest-bearing or fixed-deposit product on the API, and are sub-accounts available in sandbox?
7. How do we **close an account** by API, and what are the per-tier balance and transaction limits (including the open tier 2 maximum balance question)?
8. May the app call the card **reveal** host directly with the reveal token (so our servers never see card numbers)?
9. Anchor's **AML requirements list** from the 2026-12-09 meeting (also needed by the AML admin work).
