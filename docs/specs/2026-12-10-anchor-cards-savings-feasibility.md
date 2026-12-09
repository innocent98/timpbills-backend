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
- `savings_pockets(id, user_id, name, color, target_amount null, locked_until null, balance numeric(14,2), status active|closed, created_at, closed_at)`.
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

## 9. The 2026-12-09 UI handoff against Anchor (precise answers)

Prototype: `docs/UI-handoff/Timpbills App.html`, inventory `docs/UI-handoff/SCREEN-INVENTORY-2026-12-09.md`.

### 9.1 Interest-bearing pockets: can Anchor do it, and who pays the 15%?

**Short answer: Anchor's API cannot do it today, and as the handoff is written Timpbills would pay the 15% itself.** This is a big economics question for Adebayo, not a build detail.

- **API:** no interest, yield, lock or goal field anywhere in the deposit account, sub-account or book transfer docs. `SAVINGS` is a label. Anchor's marketing page lists "interest bearing accounts", target savings and fixed deposits with no API docs and no rates, so any such product is a sales conversation (question 6).
- **Who pays today:** nobody. Anchor shares no revenue with us, so our users' balances earn us nothing at Anchor (confirm in question 10). If the app shows "15% a year, paid every day", the interest has to come out of Timpbills money, unless a partner (Anchor, a partner bank or an investment platform) funds it.
- **The prototype's formula** is `daily interest = balance × 0.15 / 365`, simple interest, shown as "+₦X today" and paid daily into the pocket.

| Pocket money held | Interest we would pay per day | Per year |
|---|---|---|
| ₦45,000 (the prototype's demo data) | ₦18.49 | ₦6,750 |
| ₦1,000,000 | ₦410.96 | ₦150,000 |
| ₦100,000,000 | ₦41,096 | ₦15,000,000 |

- **Where such a yield normally comes from** is lending or investing the money (treasury bills, commercial paper, bank placements). Doing that with customer deposits needs a licence or a licensed partner; paying interest on wallet balances can look like deposit-taking. **Counsel must answer this before any "interest" copy ships.** The inventory flag 2 already asks it.
- **Options for Adebayo:**
  1. **No interest (recommended default).** Pockets are "set money aside for a goal", target and colour as the handoff shows, with the interest line and the daily "+₦X today" removed. No cost, no licence question.
  2. **Partner-funded rate.** Ask Anchor (question 6) and an investment partner what they can pay and who holds the money. Show "up to X%" only when a partner confirms in writing.
  3. **Timpbills-funded promotion.** A capped rate (for example on the first ₦200,000 per user, for 3 months) paid from Master as a marketing cost with an explicit monthly budget and a kill switch. Technically easy with option A pockets: a daily job pays interest from Master to the user's account (book transfer, `reward` type) and adds it to the pocket.
- Pockets in the handoff map fully to option A: name, target, colour, add money, move to balance, take everything out. The Pockets teaser on Earn and the home "Pockets" tile read the same totals.

### 9.2 Cards: does each handoff element map to Anchor's API?

| Handoff card screen | Anchor API (docs read 2026-12-09) | Maps? |
|---|---|---|
| "Naira virtual card" (card number looks like a Mastercard) | Docs and the 2026 press show a USD virtual Mastercard. Naira appears only on a marketing page. | **Unconfirmed.** Question 1. |
| Create with a **₦1,000 one-time fee**, needs ₦1,000 in the balance | Create card is `POST /api/v1/cards`. The fee is not an Anchor feature for cards (the custom-fee endpoint is documented for deposit accounts only). | **Yes, on our side:** a normal wallet debit to Master as a fee transaction before the create call; refund the fee if the create fails. |
| "It spends straight from your balance" | The docs describe debit cards (spend from a linked account balance) and prepaid cards (their own balance), decided by the enabled `productName`. The examples show a prefunded card balance filled by `POST /api/v1/card-transfers`. | **Depends on the product Anchor enables.** A linked-debit product matches the handoff. A prefunded product means we must top up the card from the balance (an "add to card" step the handoff does not have) and cannot do it in real time at the till (no authorisation hook is documented). Question 3. |
| Show or hide number, expiry, CVV; PIN row with Copy | `POST /cards/:id/reveal-token` then `GET /cards/details` returns `pan, cvv, expiryMonth, expiryYear, pin`. | **Yes.** Our servers need not hold the number if the app can call the reveal host (question 8). |
| Freeze, one tap | `POST /cards/:id/freeze` and `/unfreeze`. | **Yes.** |
| Change PIN | Only the `pin` field in the reveal answer is documented; no set or change PIN endpoint. | **Not documented.** Question 3. |
| "Spent this month" and the card payments list | `GET /card-payments`, events `cardPayment.authorized/settled/refunded/declined`; amounts in minor units. | **Yes.** |
| **Limit ₦200,000** | No per-card or monthly limit endpoint documented. | **Not as an Anchor control.** We can only enforce it by capping what we put on a prefunded card, or not at all on a linked-debit card. Question 3. |
| **Online payments** toggle (websites and apps) | No channel or toggle control documented; freeze is all or nothing. | **Not documented.** Needs a channel control from Anchor, or the toggle is an app-only wish. |
| **Night Shield "also protects card payments"** and **Large amount check** on cards | Needs an approve or decline decision at authorisation time. The docs list only after-the-fact events. | **Not possible** without a real-time authorisation hook (question 5). Until then it cannot stop a card payment. |
| **1% cashback** on card payments | No source of money known. Anchor shares no revenue; card interchange and fees are not public. | **No funding known.** Off until Anchor answers question 4. |

### 9.3 Added questions for Anchor

10. Do you share any revenue or pay interest on the balances our users hold, and could you pay interest on a pocket product (and at what rate)?
11. Linked-debit or prefunded: which card product will you enable for us, and is spending a card authorised against the live account balance?
12. Per-card controls: monthly limit, channel switches (online, ATM, POS) and a real-time authorisation decision webhook. Which exist and which are planned?
