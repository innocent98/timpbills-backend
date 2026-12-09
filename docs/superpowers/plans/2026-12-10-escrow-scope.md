# Escrow ("Buy from anyone, safely"): scope for Adebayo's decision

> **STATUS: SCOPE ONLY, not a build plan.** Escrow is a new product that appeared in the UI handoff of 2026-12-09 (`docs/UI-handoff/Timpbills App.html`, screens "Escrow" and "Escrow details") and is in no earlier plan. This file says what it is, how it would work, who holds the money, what can go wrong, and what needs deciding before anyone builds it.

## 1. The decision first

We already have an escrow partner. On 2026-11-27 Adebayo agreed to list **Weysure** (weysure.com, a Lagos escrow service, 2% buyer fee with a ₦100 minimum, Paystack-backed, has a developer API) under "More", and a real partner link is live in the app (`https://weysure.com/p/wg9fxd2v`, since 2026-12-02). Weysure's own roadmap said it was still in test phase with no real money moving as of 2026-11-17.

The handoff Escrow is a **native** version of the same idea inside Timpbills (1% fee, max ₦2,000).

| | A. Keep the partner (Weysure) | B. Build escrow natively |
|---|---|---|
| Who holds the money | Weysure | **Timpbills (through Anchor)** |
| Our legal exposure | Referral only | We hold third-party money: a regulated-looking activity |
| Effort | Done (a link) | A full backend and app feature, plus an ops team for disputes |
| Fee to the user | Weysure's 2% | 1%, max ₦2,000 (the handoff) |
| Time to value | Now | Weeks, and counsel and Anchor must agree first |

**Recommended default: A for now.** Keep the Weysure tile. Do not build native escrow until counsel says we may hold the money and Anchor agrees in writing. If Adebayo wants the handoff screens anyway, section 3 onward is the design. Either way the Home tile "Escrow" in the handoff should not ship as a native screen before that decision.

## 2. What the handoff shows

Taken from the prototype's own code (`createEscrow`, `releaseEscrow`, `esFee`, `esDaysChips`).

- **Home tile "Escrow"**, then the screen: "Buy from anyone, safely. We hold your money until you get what you paid for. Then the seller gets paid." Three steps: You pay, We hold it, Seller gets paid. "Money on hold" total and a list of your escrows (item, seller, amount, status).
- **New escrow:** seller phone number (11 digits; the screen then shows the seller's name, so the seller is expected to be a Timpbills user), "What are you buying?" (at least 3 characters), amount (₦1,000 or more), "Delivery within" chips 1, 3, 7, 14 days (default 3), **Escrow fee (1%, max ₦2,000)** and "You pay" (amount plus fee), button "Pay and hold", then the PIN.
- **Escrow details:** status, amount, item, seller, a 3-step timeline, delivery window, fee. While holding: **"I got it, pay the seller"** and **"Report a problem"**. After release: "The seller has been paid. Thank you for using Escrow."
- The prototype only has the states **holding** and **released**. Everything else below is missing from the handoff and must be designed.

## 3. Flow and states (if built natively)

| State | Meaning | Who moves it |
|---|---|---|
| `pending_seller` | Created, buyer's money is already held, seller not yet told or has not accepted. **Not in the handoff; recommended.** | Seller accepts or declines; auto-cancel after 48 hours |
| `holding` | Seller accepted. Money held. Delivery clock runs. | Buyer releases, buyer disputes, or the clock ends |
| `released` | Seller paid. Final. | Buyer taps release, or auto-release (see below) |
| `disputed` | Buyer or seller reported a problem. Money frozen. | Ops resolves |
| `refunded` | Buyer got the item amount back. Final. | Ops, seller (cancels), or seller declined |
| `cancelled` | Never started (seller declined or timed out). Buyer refunded in full, fee included. Final. | System |

Rules to settle (recommended defaults in brackets):
- **Seller must be an active Timpbills user** with a BVN-verified account [yes]; a phone that is not a user gets an invite and the escrow waits in `pending_seller`.
- **Seller acceptance** before the delivery clock starts [yes]. Without it a buyer can lock money against a stranger who never agreed.
- **At the end of the delivery window** with no action: [auto-release to the seller after 48 hours of grace, with a push and SMS to the buyer at 24 hours and at 2 hours]. Auto-refund instead is the other option; both punish one side, so ask Adebayo.
- **Fee:** charged to the buyer on top (the handoff), kept when the escrow completes, **refunded when it is cancelled before the seller accepts** [recommended], kept on a dispute either way until ops decides.
- **Limits** [₦1,000 minimum; maximum follows the buyer's tier: tier 0 to 2 ₦100,000, tier 3 ₦1,000,000; the handoff's demo shows ₦350,000, so tier 3 only]. Escrow money in hold counts toward the shared daily sending limit.

## 4. Who holds the money

Three ways, in order of how much risk we carry:

1. **Partner holds it (Weysure).** No risk to us. This is option A above.
2. **A segregated Anchor account.** A dedicated "escrow" account at Anchor (a sub-account of the FBO account or a separate deposit account, depending on what Anchor enables). Buyer pay-in is a book transfer user to the escrow account, release is escrow to seller, refund is escrow to buyer, fee goes to Master. Needs Anchor to enable the account type and to accept the use (their programme terms must allow us to hold third-party money). Sub-accounts are Live-only (see the feasibility note), so this cannot be proven on staging.
3. **Master with a ledger (the easy and the worst option).** Escrowed money sits in the shared Master account, tracked only in our database. Cheap to build and testable on staging, but customers' escrowed money then mixes with company money. **Not recommended**; counsel will likely refuse.

Whatever the choice, the ledger side in our database is: `escrows(id, buyer_id, seller_id, item, amount, fee, delivery_days, status, held_until, created_at, released_at)`, `escrow_events` (append-only history with actor and reason), `escrow_evidence` (dispute notes and uploads), and new transaction types `escrow_hold`, `escrow_release`, `escrow_refund`, `escrow_fee`. Every move uses the existing outbox and `AnchorMoneyService` pattern so a crash never loses or duplicates money.

## 5. Disputes

- **Report a problem** moves the escrow to `disputed` and freezes release. Either side can add a note and a photo or screenshot (stored like KYC documents, not in the transaction).
- Ops resolves from the admin console: release to the seller, refund the buyer, or split. Every decision is logged with the admin's id and a reason. Target time to a decision [3 working days], shown to both users.
- The handoff has no dispute outcome screens. They need designing: "We are reviewing this", "Decision: refunded", "Decision: released".
- Needs a staffed support process before launch. Without it the feature will generate complaints we cannot answer.

## 6. Money and AML risk (why this needs its own review)

| Risk | What it looks like | Control |
|---|---|---|
| **Layering and limit bypass** | A sends to B through escrow to avoid P2P or daily limits, or two linked accounts shuttle money | Count holds toward the daily sending limit; flag repeated escrows between the same two users and between users who share a device, BVN-linked family of accounts or phone contacts |
| **Mule sellers** | New accounts collect many escrows and cash out | Seller tier and age rules (24 hours or more, BVN verified), a hold of the first payout for new sellers [24 hours], per-seller weekly receive cap |
| **Scam sellers (victims lose money)** | A fake listing; the buyer releases or the window auto-releases | Auto-release only after warnings; a "Report a problem" that stays open for 7 days after release for fraud reports; seller rating later |
| **Fake disputes** | Buyer disputes after receiving the goods | Evidence rule, repeat-dispute limits, ops review |
| **Referral and cashback farming** | Two accounts transact to trigger rewards | Escrow does not count for referral, cashback, tasks (decide: exclude) |
| **Sanctions and illicit goods** | Escrow used to pay for prohibited goods | Item text screening against a block list; ops flag |
| **Regulatory** | Holding funds for a transaction between two parties may need a licence or a licensed partner | **Counsel opinion before any build.** We do not claim a legal conclusion here |

AML tooling: the AML admin work (`tb-aml-admin`) should treat `escrow_*` types as a flaggable category and expose hold, release and dispute to the same case queue. A rule set for the section above should be agreed with that session before building.

## 7. If Adebayo says "build it": the smallest safe version

1. Counsel opinion and Anchor's written agreement (blocking, not a task).
2. Staging build against Anchor's normal sandbox using option 2's ledger split for tests, with the account type swapped for the segregated account when Anchor enables it. Backend: tables above, state machine, auto-release job, dispute endpoints, admin resolution, limits and AML flags. Opus review (money held for third parties).
3. FE guide from live staging captures, SOP, checklist.
4. App screens at 100% parity with the handoff plus the missing states (seller accept, disputed, refunded, cancelled).
5. Ops runbook: who resolves disputes, how fast, what proof counts.

## 8. Questions for Adebayo (answer "approve with defaults" to keep partner-only)

| ID | Question | Recommended default |
|---|---|---|
| E1 | Build native escrow, or keep the Weysure partner link? | **Keep Weysure. Do not build native yet.** |
| E2 | If native: who holds the money? | A segregated Anchor account, only after Anchor agrees; never the shared Master account. |
| E3 | Seller must accept before the clock starts? | Yes. |
| E4 | End of window with no action: release or refund? | Auto-release after 48 hours of grace and warnings. |
| E5 | Fee when cancelled before the seller accepts? | Refunded. |
| E6 | Limits | ₦1,000 minimum; tier 0 to 2 up to ₦100,000, tier 3 up to ₦1,000,000. |

## 9. Questions for Anchor and counsel

- **Anchor:** may we hold customers' money for escrow under our programme? Can you enable a segregated account for it? How are disputes and returns handled if a payment is reversed after release?
- **Counsel:** does holding buyer funds for a seller need a licence or must it go through a licensed escrow partner? What wording may we use ("we hold your money") in the app and marketing?
