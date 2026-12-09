# Escrow through the Weysure partner link: integration plan

> **STATUS: PLAN, nothing built.** Adebayo's decision (2026-12-10, relayed by the lead, restated by him directly): Escrow is delivered by the **Weysure partner link** (`https://weysure.com/p/wg9fxd2v`, already in the app, opened in our in-app browser). **We are not integrating Weysure's API, and not building native escrow.** This file replaces the earlier native-escrow scope. It says what Weysure does for the user once the link is opened (read from Weysure's code and docs, **read-only**, nothing run, no key used), what the handoff Escrow screens need, where they do not match what Weysure does, and the small set of tasks. Decisions W1 to W6 (section 5) each have a default.
>
> **Sources read** (`/Users/adebayovictor/Documents/Beyric/projects/weysure/`): `Weysure-API/app/api/v1/endpoints/{escrow,dispute,users}.py`, `Weysure-API/docs/fe-integration-guide-{partners,disputes,escrow-timers,deal-invites,wallet-origins,dva}.md`, `Weysure-API/docs/superpowers/specs/2026-11-16-partner-program-design.md`, `docs/handbook/{partners-and-roadmap,trust-and-safety}.html`. Weysure main was at `fcf303c6`. **(code)** = read in code, **(doc)** = from Weysure's own docs, **(unverified)** = not confirmed.

## 1. Short answer

1. **The whole escrow journey happens on weysure.com inside our in-app browser.** Sign-up, BVN and selfie check, wallet top-up, creating a deal, delivery, release and disputes are all Weysure's screens and Weysure's rules. No Timpbills money moves, so **Timpbills has no custody, no ledger rows and no new AML exposure** from this feature.
2. **Our part is small:** the Home "Escrow" tile, an intro screen, the link and a "Back to Timpbills" return. Weysure already tags people who sign up through our link and pays us a share of its fee when their deals are released (rate not stated in what I read).
3. **The handoff's New escrow and Escrow details screens cannot be built natively** under this decision. They describe a wallet-funded flow with Timpbills' own fee, seller phone and "Money on hold" list. Those belong to Weysure's screens now. Section 3 lists each mismatch so Adebayo can rule on the handoff copy.
4. **Weysure is not live.** Its own handbook says test phase, no customer money has moved, and launch gates are open (real Paystack and Dojah keys, a real ₦100 test, a legal decision on where escrowed money sits, a penetration test). We must not promote the tile in a production release before Weysure confirms it is live (W5).

## 2. What the user gets inside Weysure (code, doc)

| Topic | What Weysure does |
|---|---|
| Account | Own sign-up through our link, tagged to us first-touch. Email, then phone (Tier 1), then BVN and selfie (Tier 2). Withdrawing needs Tier 2. **A second KYC**: a Timpbills user has to verify again |
| Finding the seller | By **exact username**, not phone number (an email invite exists for someone without an account) |
| Paying | From a **Weysure wallet**: card top-up (₦50,000 per card payment, spend-only) or a bank transfer to the user's own Weysure virtual account (Tier 2, switched off at last record). Top-up money cannot be withdrawn |
| **Fee** | **2% of the deal, minimum ₦100, maximum ₦50,000**, paid by the buyer on top. The handoff says 1%, max ₦2,000 |
| States | `INVITED`, `PENDING_ACCEPTANCE`, `IN_ESCROW`, `DELIVERED`, `CONFIRMED`, `DISPUTED`, `RELEASED`, `CANCELLED` |
| Delivery clock | Buyer has 24 hours after "delivered" to confirm or dispute; **no action means automatic release to the seller**, with reminders at 6 hours and 1 hour. Digital or service deals use a deadline set per deal (1 to 2160 hours); other delivery methods use platform deadlines. An overdue delivery cancels after 7 days |
| Release | Buyer confirms receipt, or the timer |
| Disputes | Buyer or seller, only while `IN_ESCROW` or `DELIVERED`, one at a time. Money freezes. **A Weysure admin decides** (buyer, seller or split). Private evidence uploads |
| Seller payout | Into the seller's Weysure wallet, then a withdrawal to a bank account **in the seller's own name** (Tier 2). This can be their Timpbills account number, but it is a bank transfer, not an instant wallet credit |
| Limits by tier | Per deal: Tier 0 ₦50,000, Tier 1 ₦200,000, Tier 2 ₦3,000,000, Tier 3 ₦50,000,000. Weysure's target deals are ₦150,000 to ₦3,000,000 |
| Partner link | `/p/<code>` sets the tag. Weysure supports an approved return page so its site can show a "Back to <partner>" button: `GET /partners/public/{code}/return?url=` approves a URL only if the partner registered that host and path. **No iframe** (the site refuses framing), so a full-screen web view only. Passkey sign-in can fail inside some web views; email and authenticator codes still work |
| Partner commission | Share of Weysure's fee, earned when a deal is released, reversed on a refund or lost dispute, payable after a 14-day wait, paid by hand monthly, with a read-only partner portal (2FA). Rate, cap and attribution period are set per partner by Weysure |

## 3. The handoff screens against the link-out

| Handoff element | Under the link-out | Verdict |
|---|---|---|
| Home "Escrow" tile, headline "Buy from anyone, safely", 3 steps (You pay, We hold it, Seller gets paid) | Can be our intro screen with one button that opens Weysure | **Ship (W-1)**, with the wording fix in W3 |
| New escrow: seller phone, item, amount, delivery chips 1, 3, 7, 14 days, 1% fee (max ₦2,000), "Pay and hold" with PIN | Weysure's own new-deal screen: seller **username**, its own delivery methods, **2% fee**, pays from its own wallet | **Not built by us.** The handoff screen is dropped (W1) |
| Escrow details: timeline, "I got it, pay the seller", "Report a problem" | Weysure's deal page and its dispute flow | Not built by us (W1) |
| "Money on hold" total and escrow list on our screen | We have no data (no API, by decision) | **Not shown** (W2) |
| The seller paid into the Timpbills wallet | Paid into the Weysure wallet, withdrawn to a bank account | Say it on the intro (W4) |
| PIN prompt before paying | Weysure has its own sign-in and step-up | No Timpbills PIN is involved |

## 4. Our side of the work

**Existing, no change needed:** `kWeysureEntry` under SHOPPING (`lib/features/dashboard/presentation/widgets/services_catalog.dart:261`), route `Routes.weysure` (`/partners/weysure`), `PartnerWebPage` (`lib/features/partners/presentation/pages/partner_web_page.dart`), and the link in `lib/core/config/env.dart:30-33` for every flavor (since 2026-12-02).

**New and small:** the intro screen (W-1) and an optional return URL (W-2). **No backend change, no migration, no webhook, no money, no new endpoint.** Nothing here needs the Sogo or Anchor work and it can ship on its own.

## 5. Decisions (answer "approve with defaults")

| ID | Question | Recommended default |
|---|---|---|
| **W1** | The handoff's New escrow and Escrow details screens | **Not built.** Escrow is Weysure's screens inside our browser. Tell the design owner so the handoff is not held to parity on those two screens |
| **W2** | "Money on hold" card and escrow list | **Hidden.** We hold no escrow data |
| **W3** | Wording, including the handoff's "We hold your money" and the 1% fee line | Say "**Weysure** holds your money until you get what you paid for". Do **not** show a fee number (Weysure's is 2%, min ₦100, max ₦50,000). Counsel should read the wording, because Weysure itself says escrowed money sits in its Paystack account pending a legal decision |
| **W4** | What the intro tells users up front | Four short lines: you will sign up on Weysure (a separate quick ID check), sellers are found by username, Weysure's fee applies and is shown before you pay, and the seller is paid into their Weysure wallet |
| **W5** | When does the tile go to production? | **Not until Weysure confirms it is live with real money.** While Weysure is in its test phase, show it on staging only or with a "Launching soon" state. Adebayo asks Weysure |
| **W6** | Should the "Escrow" tile on Home and the SHOPPING "Weysure" entry both exist? | **One entry:** the Home tile opens the intro and the SHOPPING entry stays. Both lead to the same Weysure link |

## 6. Tasks

| # | Task | Where | Notes |
|---|---|---|---|
| **W-0** | Adebayo asks Weysure the questions in section 7 | No code | W5 depends on the answer |
| **W-1** | Escrow intro screen: headline, 3 steps, "Powered by Weysure" line, the W4 notes and one button "Open Weysure" that pushes `Routes.weysure`; Home "Escrow" tile points to it; design-system components only; no fee number; no em or en dashes; widget tests | Mobile `main` | The only task safe to start now. No backend |
| **W-2** | Register our return page with Weysure and show "Back to Timpbills" from the web view | Mobile, plus Weysure admin | Only if Weysure registers our `return_url`. Optional |
| **W-3** | Write down the partner commission terms (rate, cap, attribution period, payout schedule, reversal rule) | Adebayo with Weysure | Revenue only. Never promised in app copy. Not a cashback source (Earn section of the Sogo plan) |
| **W-4** | SOP and master checklist entry | Docs | A guide for the FE is not needed: there is no new API |

## 7. Questions for Weysure

1. Is the partner link live for real money, and when? Which launch gates are still open?
2. Can you register our app's return page for the "Back to Timpbills" button?
3. Commission terms for our tag: rate, cap, attribution period, payout schedule.
4. Does the sign-up page work in our in-app browser on Android and iOS (the passkey caveat above)?
5. Can a Timpbills user who is already BVN-verified skip or shorten your identity check? (If not, we tell users they will verify twice.)
6. Is a lower partner fee possible? (Not required; only if Adebayo wants parity with the handoff's 1%.)

## 8. AML and limits

- **Not our money, not our rules.** Escrowed funds, KYC tiers, per-deal and 30-day limits, own-name withdrawals, risk holds and dispute handling are all Weysure's. Nothing passes through the Timpbills wallet or Anchor, so `OutboundLimitService.COUNTED_TYPES` (today `p2p_sent` and `bank_transfer`) is unaffected, and there is nothing for the Timpbills AML admin queue to see beyond the user's own bank transfers.
- **Our exposure is reputational and referral-based:** the tile tells users Weysure is safe. Weysure's own handbook lists the holding of funds in its Paystack account, an open licence question for a distribution partnership, and the pending penetration test as unresolved. This is why W5 holds the production release and W3 limits the wording. Counsel should see our listing text.
- **A user withdrawing from Weysure into their Timpbills account** arrives as a normal inbound bank transfer. Nothing special is needed.

## 9. Verification status

| Claim | Basis |
|---|---|
| Weysure's flow, fees, limits, states, delivery clocks, dispute rules | Weysure's own docs and code. **Nothing was run.** No Weysure endpoint was called and no key was used |
| Link, tile and route already exist in the app | Read in `../timpbills` (`env.dart`, `routes.dart`, `app_router.dart`, `services_catalog.dart`) |
| Weysure is in a test phase | Its handbook (files last edited before 2026-12-01). **Re-check before any release** (W5) |
| Whether Weysure's sign-up works in our web view on a real device | **Unverified**; question 4 |
