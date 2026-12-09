# AML Controls and Admin Back-Office (Implementation Plan)

> **STATUS: APPROVED 2026-12-09 17:38 WAT by Adebayo ("Approve with defaults"): N1 to N21 = the recommended defaults, plan as written.** Open items that do not block the build: Anchor's answers (section 2), his lawyer's text (N17, N20), a second admin (N2, break-glass until then). Original wording: Reply "approve with defaults" and the build starts exactly as written. Every call that is his is in section 1 as **NEEDS ADEBAYO**, each with a recommended default. Nothing in this plan changes production; everything is built and proven on staging.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Every task follows the same loop (write the failing test, run it and see it fail, write the code, run it and see it pass, commit); the loop is stated once here and in Global Constraints and not repeated per task.

**Goal:** Give Timpbills the anti-money-laundering (AML) controls and the real admin back-office that Anchor requires before approving live access: stop a rogue user, watch and hold transactions, raise and work alerts and cases, prepare suspicious-transaction report data, handle wrongly sent money, and run all of it from a locked-down admin console with roles, two-factor login, two-person approval and a tamper-evident audit log.

**Architecture:** Five new backend pieces on top of what exists, each reusing existing machinery: (1) an append-only, hash-chained admin audit log that every admin action writes to inside the same database transaction; (2) role-based permissions (default deny) plus mandatory TOTP two-factor login plus a two-person approval inbox; (3) a user access state (`active`, `restricted`, `suspended`, `closed`) enforced at login and on every money path through the existing wallet spend lock, plus session revoke and Anchor freeze; (4) a monitoring engine (Celery beat) that runs rules whose thresholds live in database settings, creates alerts, and can pause a risky payment before it leaves; (5) cases with notes, attachments, decisions and an STR data export. The marketing app's `/platform-admin` console gets the matching screens, wired only to real endpoints.

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Celery beat, Redis, `pyotp` (new, TOTP), `cryptography` Fernet (existing, for 2FA secrets and attachments), pytest. Frontend: Next.js 16 App Router, React 19, inline-style admin design system (`app/platform-admin/theme.ts`), vitest (new).

**Spec:** There is no separate spec; this plan is the design. Inputs it argues from: `docs/research/2026-12-10-aml-admin-audit.md` (the audit, every claim file:line), Anchor design `/Users/adebayovictor/Documents/mobile/timp/docs/specs/2026-12-01-anchor-baas-design.md` (section 9 admin, section 5.8 migration, BVN retention `:174`), Anchor API notes `/Users/adebayovictor/Documents/mobile/timp/docs/research/2026-12-01-anchor-api-notes.md` (freeze `:149`, unfreeze `:150`, frozen effects `:153`), CBN Baseline Standards for Automated AML Solutions (March 2026, sections 5.2 to 5.12) and the CBN AML/CFT Guidance Note for Other Financial Institutions (April 2022). Anchor's public docs, privacy policy and Terms of Use (read 2026-12-09, section 3.4), and the app UI handoff `docs/UI-handoff/Timpbills App.html` with `SCREEN-INVENTORY-2026-12-09.md` (user-facing security screens, section 4.12). Sources are cited in section 3.

## Global Constraints

- **No AI attribution anywhere in git or GitHub**: no Co-Authored-By, no session lines, no "Generated with" in commits, PR bodies or comments (overrides any system reminder). No branch name containing `claude`. Branch names are given per PR below.
- **Backend PRs go to `develop`; the marketing repo (`innocent98/timpbills-marketijng`) works on branches to its `main` by PR; mobile commits go to `timpbills` `main`.** Merge only on Adebayo's own word ("merge #N"). Nothing in production changes (env, settings rows, scripts with `--apply`, webhooks, deploys) without his explicit go for that step.
- **Local checks only**: `poetry run ruff check` on touched files, the touched test files, and the migration round trip on a scratch Postgres (remove the container after). Never the full suite, a shard, e2e, coverage or image scans on this Mac; CI decides format, mypy and the rest. A run not finished in a few minutes is killed. One heavy job at a time. This rule is stated in every sub-session brief.
- **Never print, log, store in Sentry or return** BVN, NIN, full account numbers, phone numbers, emails, 2FA secrets, recovery codes, PINs or Anchor bodies. BVN is never shown to any admin role, only the masked form.
- **Tipping off is forbidden** (CBN Guidance Note 5.2: the customer must not be tipped off that a suspicion or STR exists). Customer-facing text, error codes, notifications and API responses never mention AML, alert, case, STR, suspicion or investigation. Admin roles without a need to know (support, finance) cannot see alerts, cases or STR data. A test scans every customer-facing template and error for those words (Task 8).
- **Fail closed for stored restrictions, fail open for the rule gate**: a user flagged `restricted` or `suspended` or a wallet hold is a stored fact and is always enforced; if the real-time rule gate itself errors, the payment is allowed and an alert-of-the-failure is raised, so an AML bug can never take payments down.
- **Every admin write** (a) needs a permission, (b) records an audit row in the same database transaction (if the audit insert fails the action rolls back), (c) takes a reason where the action touches a person or money.
- **Thresholds are database settings, not code.** Code carries only the seeded defaults and the validators.
- Money is `Decimal` naira (`NUMERIC(14,2)`) or integer kobo at the Anchor edge; never floats.
- Copy for users: no em or en dashes, design-system components, full-width bottom sheets.
- Alembic: new migrations chain from the current develop head (`202612110001` today; re-check before each PR), filename `YYYYMMDDNNNN_<desc>.py`, one head, upgrade, downgrade, upgrade verified on a scratch Postgres.
- Docs per PR: SOP in `docs/sop/`, ticks in `docs/checklist/master-build-checklist.md`, FE guide `docs/fe-integration-guide-admin-*.md` from **live staging captures only** (never invent a payload; gaps labelled inline), per the company rule.

## Review Focus

Failure modes the design implies but that are easy to miss; each has a pinning test in the owning task.

1. **A route added without a permission is open to every admin** (today's behaviour). Test iterates every route under `/admin` and fails if one lacks a permission declaration (Task 2).
2. **Two reasons, one lock.** `wallets.spend_locked` holds one reason. A compliance lock must not be cleared by a KYC upgrade, and lifting it must put back an `over_cap` lock if the balance still exceeds the cap (Task 5).
3. **Self-approval and replay.** The requester approving their own request, approving twice, approving after expiry, or approving an action whose payload changed after the request (Task 4).
4. **Audit atomicity.** If the audit insert fails, the action must not have happened; and nobody (including the app role) can update or delete audit rows (Task 1).
5. **A release token is a key to one specific payment.** A released hold must only let through the same user, amount, recipient, and rail once, within 24 hours (Task 6).

---

## 1. Decisions needed from Adebayo (answer "approve with defaults" to take all of them)

Plain words, one line each. None of them blocks starting Tasks 0 to 3 (the foundations); N1 and N2 are needed before the first real approvals can be used.

| # | The question in plain words | Recommended default |
|---|---|---|
| N1 | Who is the **compliance officer** (the named person responsible for AML; regulators expect one)? | You, as interim, and you name a dedicated person within 30 days. The system has a `compliance` role ready for them. |
| N2 | **Two-person approval** needs two real people. Who is the second admin? | You plus one trusted person. Until they exist, you may approve your own requests in an emergency ("break-glass"): it needs a written reason, is flagged red in the audit log and in a weekly report, and we switch it off when the second person is added. |
| N3 | When a user is **suspended**, do we also freeze their Anchor account? (Frozen means money coming IN is bounced back to the sender too.) | Yes on suspend. No on restrict (a restricted user can still receive money). |
| N4 | What does **restrict** mean? | Receive only: money can arrive, nothing can leave, including bill payments. The user can still sign in and see their balance. |
| N5 | Do we **tell the user** when they are restricted or suspended? | Yes, with neutral wording that never says why ("we have limited some actions on your account, please contact support"). Compliance can switch the message off per case with a written reason (needed when law enforcement asks for silence). |
| N6 | **Automatic holds**: which rules may pause a payment before it leaves, rather than only raise an alert? | Alert only on every rule, except two clearly high-risk ones that may pause the payment until a reviewer releases it: repeated rapid in-and-out of money (R04) and a single transfer of ₦3,000,000 or more to a first-time recipient (R07). First 7 days on staging run in shadow mode (alerts only, no holds). |
| N7 | **How fast** must alerts be reviewed? | High: 1 business day. Medium: 3 business days. Low: 7 days. Reports of wrongly sent money: 4 business hours to first contact. Overdue items show red and email the compliance officer. |
| N8 | Which actions need a **second person's approval**? | Reactivating a user who was restricted or suspended for AML reasons; a manual refund above ₦50,000; any change to limits or AML rule thresholds; changing an admin's role or resetting their 2FA; forcing money back from a recipient; paying out a closing account's balance. |
| N9 | **Admin session rules** | Two-factor login mandatory for every admin; signed out after 30 minutes idle and 12 hours absolute; at most 3 sessions; no IP restriction (office addresses change; revisit later). |
| N10 | **Wrongly sent money (recall)**: how do we get it back? | Consent first: we contact the recipient and ask them to send it back; compliance may place a hold on exactly the disputed amount while we ask; forcing money back from a recipient without their agreement needs compliance plus a second approver plus a clause in your Terms and Conditions (please ask your lawyer). |
| N11 | How long do we **keep** AML records (cases, alerts, STR data, audit log)? | 7 years from case closure or account closure, whichever is later (the CBN guidance says at least 5; your accountant or lawyer should confirm). Nothing is deleted by code in this build; deletion stays a manual, approved step. |
| N12 | **Sanctions and PEP checking** (PEP means politically exposed person: officials and their families) | Build the hook and an internal watch list now; no paid provider yet. Revisit once Anchor tells us what they already screen. Options and costs are in section 3.3. |
| N13 | **Case attachments** (ID copies, bank letters) storage | Encrypted inside our own database, max 5 MB, PDF, PNG or JPG only (we have no private file store; the avatar store is public). |
| N14 | **Device ID** from the app so we can spot one phone shared across accounts | Yes: the app sends a random per-install ID with each request (no personal data). Needs a small app release; the rule stays dormant until builds carrying it are in use. |
| N15 | **Staging admin accounts** so the build can capture real responses for the front-end guide | Yes: two throwaway test admins on staging only, credentials in the gitignored secrets file, you type the sign-in permission in the build session. |
| N16 | **Who files the STR** (suspicious transaction report) with the NFIU? | We build the data export now; who files and whether Timpbills needs its own filing account is Anchor's answer (section 2). Until then compliance hands the export to Anchor. |
| N17 | **Terms and Conditions** must allow holds, restriction and recalls | Your action, not code: ask your lawyer to add clauses (right to restrict or hold funds under review, recall of mistaken transfers, record keeping). Not a blocker for the build, a blocker for using holds on real customers. |
| N18 | The app's planned **Night Shield / Large amount check** (a face check before big transfers) and our AML holds: how do they fit? | One shared checkpoint in the payment path. The customer's own protections are theirs and can only add friction; admin holds always win and cannot be switched off by the customer. Once the face check exists, AML rules may ask for that same face check as a middle step before a hold. Until then AML rules pause (hold) or alert, as in N6. |
| N19 | **Escrow** (the app shows a "buy from anyone, we hold the money until delivery" screen): launch it? | Not until a lawyer confirms whether holding buyers' money is a licensed activity and Anchor confirms they allow it (their Terms are silent on escrow). The plan reserves the AML hooks (checkpoint rails, rules) so it can be added safely; it is not built here. |
| N20 | **Privacy notice and consent**: Anchor's policy says it uses our customers' data for AML and shares it with partner banks, regulators and police and keeps it 5 years after last use. Anchor says nothing about what we must tell our own users | Your action with your lawyer: a Timpbills privacy notice and sign-up wording that say the same things (AML checks, sharing with Anchor, partner banks and authorities, keeping records at least 5 years even after account deletion, automated monitoring). We build the in-app text once approved (Task 14). |
| N21 | **Business customers** (Anchor has a separate business KYB route) | Individuals only for now. If you ever onboard businesses, the plan has hooks (customer type, ₦10,000,000 corporate threshold) but needs its own plan (directors and owners checks). |

---

## 2. Questions to take back to Anchor, and what their public documents already say

**There is no written AML list from Anchor** (the requirements were said verbally in the meeting). So this design is built from the CBN rules (section 3), Anchor's public documents (section 3.4) and standard practice; the questions below are what to take back so we can match their exact expectations. If Adebayo gets a written list, any item not covered by section 3.2 becomes an extra task before approval.

**What Anchor's public documents already answer** (details and sources in section 3.4): account freeze and unfreeze exist; there is no lien, no post-no-debit, no customer restrict, no account close and no reversal endpoint; sanctions and PEP checks and "ongoing monitoring" are mentioned only conceptually; the 2022 Terms of Use put licences and compliance with law on the partner and say Anchor "may" provide AML compliance services only if we subscribe to them.

| # | Ask Anchor | Why it matters |
|---|---|---|
| Q1 | Exactly which AML controls do you require from us before live access? A written list or template? | We map each to a built control and evidence. |
| Q2 | Does Timpbills file its own STRs and register on the NFIU goAML portal, or do you file for us from our reports? Who is the contact for suspicious activity reports and how fast do you want to hear (24 hours)? | Decides the export format and ownership (N16). |
| Q3 | Do you provide an API or dashboard control to **freeze, restrict (receive only), or unfreeze a customer or account**? The docs show account freeze (`POST /api/v1/accounts/{id}/freeze`) and unfreeze (`POST /api/v1/accounts/unfreeze`) only; the allowed reasons beyond FRAUD are undocumented, and the freeze response says `frozenBy: CUSTOMER` for a freeze we started. Is there a lien, post-no-debit or credit-only control, a customer-level block, an account close? Can you confirm what `frozenBy` means? | We can restrict locally, but a hold enforced only by us cannot stop a direct Anchor action. |
| Q4 | When an account is frozen, what happens to **incoming** money (our sandbox bounces it with `ACCOUNT_FROZEN_DESTINATION`)? Can we freeze debits only? | Decides N3. |
| Q5 | Do you run **transaction monitoring** on our customers' accounts already? Do you require us to run our own tool, or is a rules engine plus case management like this one acceptable? | Avoids building what you already do, or missing a mandated tool. |
| Q6 | What do you already screen for **sanctions and PEP**, at onboarding and ongoing? Can you share match results with us? | Decides N12. |
| Q7 | **KYC refresh cadence** you expect (for example 1, 3, 5 years by risk level) and whether you or we trigger re-verification. | We have no KYC expiry today (audit A5). |
| Q8 | **Recall of a mistaken transfer**: do you offer a recall, return or reversal API, or a process through your bank? Can book transfers between customers be reversed by us? | Decides whether recall is consent-only (N10). |
| Q9 | Limits: per-account limits, and the tier 2 maximum balance (already open). | Existing open item. |
| Q10 | Record retention and format you require, and whether you want a periodic return (monthly) from us. | Retention default N11. |
| Q11 | Does the CBN Baseline Standards circular (10 March 2026) apply to Timpbills directly or through you? The roadmap deadline for institutions was 10 June 2026. | We found the circular addresses payment service providers and other financial institutions; whether an app on your licence is covered is not stated. |
| Q12 | The docs show `DELETE /api/v1/customers/{id}`. What exactly does it do to the customer, their account and their money? (We will not test it.) | It may be the only offboarding control; unclear if it closes or freezes. |
| Q13 | Is there a **statement or transaction history API** (the docs list statement events but no endpoint; `GET /api/v1/transactions?accountId=` exists)? | The app's new Statements screen and our records. |
| Q14 | Your Terms (section 18.1) say you may provide **AML compliance services** to partners who subscribe. What are they, what do they cost, and do you expect us to take them? Section 9.2 says your compliance policy is shared before go-live: please send it. | We may already be able to buy part of what we are building, or be expected to. |
| Q15 | Your Terms (section 9.4) let you charge costs, including dispute fees, against our settlement account, and the docs say the master account can be auto-debited for disputes. How are we notified, with what reference, and what is the dispute process? | We add an alert for unexplained Master account debits. |
| Q16 | What do you require us to **tell our customers** (privacy notice, consent, acceptable use) given your privacy policy covers AML data sharing? Is there a template? | N20. |
| Q17 | The Terms list prohibited uses only as sanctioned persons and illegal transactions. Are **betting wallet funding, escrow, virtual cards and savings pockets** allowed on our account, and with what extra controls? | The app handoff includes all four. N19. |

---

## 3. Regulatory facts this design rests on (not legal advice)

Compliance officer or accountant to confirm every row before we state it to Anchor. Confidence: **High** = read in the primary document; **Medium** = consistent across secondary sources; **Low** = one secondary source.

### 3.1 Rules

| Rule | What it says | Source | Confidence |
|---|---|---|---|
| STR timing | Report any suspicious transaction to the NFIU **not later than 24 hours**, with the reasons and actions taken and the identity of the principal (Regulation 31(3)) | CBN AML/CFT Guidance Note for OFIs, April 2022, section 5.2, page 28 (<https://www.cbn.gov.ng/out/2022/fprd/combineddoc_guidance.pdf>) | High (text read; the note is guidance, the Regulation prevails) |
| No STR threshold | No monetary threshold applies to suspicious transactions; attempted transactions are reportable too (Regulation 31(4)) | same, section 5.2, pages 27 to 28 | High |
| No tipping off | The customer must not be told of a suspicion or an STR; internal access limited to the compliance head and need-to-know | same, page 28 | High |
| Document decisions not to file | Procedures must cover documenting decisions not to file an STR and closing accounts after continuing suspicion | same, section 5.2.1, page 29 | High |
| CTR | Cash transactions of ₦5,000,000 or more (individual) or ₦10,000,000 or more (corporate) reported to the NFIU within 7 days; copies kept 5 years | same, section 5.1, page 27 | High for cash. The Money Laundering (Prevention and Prohibition) Act 2022 is reported by secondary sources to cover any single "transaction, lodgment or transfer" above the same amounts within 7 days (<https://pwc.com/ng/en/assets/pdf/regulatory-alert-an-overview-of-the-money-laundering-act-2022.pdf>), **Medium**, conflict not resolved. Timpbills handles no cash; our tier 3 per-transfer limit is exactly ₦5,000,000, but inbound credits can exceed it. Conservative choice: export every single movement of ₦5,000,000 or more as a CTR-style report for compliance to judge |
| Foreign transfers | Secondary sources say transfers above USD 10,000 must be reported within one day under the 2022 Act | secondary only | Low; not applicable today (no foreign transfers) |
| Record keeping | Records required by the AML laws are kept **at least 5 years** and made available to authorities on time | Guidance Note section 9.2 Maintenance of Records, pages 48 to 49 (Regulation 29) | High (start of the period not stated in what was read; secondary sources say after the relationship ends) |
| Compliance officer and training | A designated person identifies and reports suspicious activity; written training programme; compliance officer professional training | Guidance Note sections 2.6, 2.9 | High |
| Automated AML solution | All CBN-regulated banks and other financial institutions must operate an automated AML solution calibrated to size and risk. Implementation starts on issue (10 March 2026), a roadmap to the CBN Compliance Department within 3 months, full compliance in 18 months for banks and **24 months for other institutions (10 March 2028)**. Addressed to banks, mobile money operators, international money transfer operators, other financial institutions and **payment service providers** | CBN circular BSD/DIR/PUB/LAB/019/002 and Baseline Standards, March 2026, scope and section 4 (<https://www.cbn.gov.ng/Out/2026/CCD/CBN%20issues%20Baseline%20Standards%20for%20Automated%20Anti-Money%20Laundering%20Solution.pdf>) | High that the text says this; **whether Timpbills is covered directly or through Anchor is unknown** (Q11) |
| goAML | STRs and CTRs are filed on the NFIU goAML portal; the NFIU upgraded it in January 2026 and from 1 February 2026 rejects reports failing stricter validation | <https://www.mondaq.com/nigeria/financial-services/1727820/nfiu-upgrades-goaml-platform-key-updates-reporting-entities-must-note> | Medium |
| NFIU suspension power | One secondary source says the NFIU may stop a suspicious transaction for up to 72 hours | secondary only | Low |

### 3.2 What the Baseline Standards ask for, mapped to this plan

| Baseline section | Requirement in short | Where this plan meets it |
|---|---|---|
| 5.2 CDD / KYC | KYC data linked to monitoring; periodic and event-driven review; investigators see KYC next to transactions | customer risk rating and alert detail view (Tasks 7, 8); KYC refresh is an open Anchor question (Q7) |
| 5.3 Sanctions / PEP | screening at onboarding and ongoing, fuzzy matching, internal watch lists, hold on a confirmed match, logs proving it | screening hook, internal watch list, hold action (Task 10) |
| 5.4 Risk assessment | customer risk rating | `users.aml_risk_rating` with history (Task 8) |
| 5.5 Monitoring | configurable rules, pre-emptive alerts and temporary holds where justified, one alert view with KYC, risk and history, documented thresholds reviewed yearly, **documented review time limits for high alerts**, automated closure only for low-risk with back-testing | rules engine, holds, SLAs, tuning report (Tasks 6, 7) |
| 5.7 Case management | create, assign, prioritise cases; role-based workflow with **maker-checker**; full audit trail; case reports | cases and approvals (Tasks 4, 8) |
| 5.8 Reporting | semi-automated STR, SAR, CTR, FTR generation, internal management reports, governance review before filing | STR and CTR data export, monthly summary (Task 11) |
| 5.9 Audit and governance | **tamper-proof, immutable** audit trail of user and system activity including configuration changes and alert dispositions; segregated and periodically reviewed access rights; searchable | audit log with hash chain, roles, access review report (Tasks 1, 2) |
| 5.12 UI | dashboards, configurable rules under change control | admin screens, settings under approval (Tasks 4, FE) |
| 6 Third parties | vendor policy covering procurement, support and exit | note for Adebayo: write a one-page vendor policy covering Anchor, Dojah, any screening provider (not code) |

### 3.3 Sanctions and PEP provider options (for N12; prices are not published and must be quoted)

| Option | What it gives | Cost evidence | Notes |
|---|---|---|---|
| Dojah AML screening (we already use Dojah for KYC) | international sanctions, PEP and adverse media screening via API | the vendor's own comparison page says plans start "as low as $0.06 per API call"; full price on request (vendor claim, not verified) | simplest to add, same contract |
| Youverify | sanctions, PEP, monitoring, goAML tooling | bundled monthly plans, no published per-check price | heavier, could also supply case management |
| ComplyAdvantage | global lists and monitoring | a developer roundup mentions a free starter plan (unverified) | strong data, foreign vendor |
| Do it ourselves with free public lists (UN Consolidated List, the Nigerian Sanctions Committee list, OFAC) | sanctions only, fuzzy name match nightly | free to download (from general knowledge, verify) | **no PEP data**: PEP lists are commercial; our own matching needs tuning |
| Do nothing yet, build the hook | `ScreeningProvider` interface plus an internal watch list | nil | **the default**; revisit after Q6 |

### 3.4 What Anchor publishes (read 2026-12-09; Anchor is not a bank, banking is by its CBN-licensed partner banks)

| Topic | What the page says | Source | Confidence |
|---|---|---|---|
| Account freeze | `POST /api/v1/accounts/{id}/freeze` with `freezeReason` (only `FRAUD` is shown) and `freezeDescription`; response `frozen: true`, `frozenBy: CUSTOMER`, status stays `ACTIVE` | <https://docs.getanchor.co/docs/manage-deposit-account.md> | High (text read; sandbox probed earlier) |
| Account unfreeze | `POST /api/v1/accounts/unfreeze` with the account id in the body (asymmetric with freeze) | same | High; not yet probed by us |
| Events | `account.frozen`, `account.unfrozen`, `account.closed`, `nip.transfer.reversed` exist; no payload schema is documented for them | <https://docs.getanchor.co/docs/event-types-1.md> | High |
| Customer removal | `DELETE /api/v1/customers/{id}` (the page wording calls it an update, a copy error); effect on the account not documented | <https://docs.getanchor.co/docs/manage-individual.md> | High that it exists, unknown meaning |
| Lien, post-no-debit, restrict, block, account close, reversal or recall endpoint | not found | checked account, customer, bank transfer and book transfer pages | Medium (12 pages read, the API reference index was not fully read) |
| Sanctions, PEP, ongoing monitoring | mentioned only conceptually; no endpoint or result schema; no transaction monitoring feature | <https://docs.getanchor.co/docs/overview-15.md> | Medium |
| KYC tiers | individuals: tier 0 default, tier 1 BVN, date of birth, gender, tier 2 manual document review; no limits or caps configuration documented | <https://docs.getanchor.co/docs/individual-customer-kyc.md> | High |
| Business customers (KYB) | separate route `POST /api/v1/customers/{id}/verification/business`, webhooks for documents; nothing about directors or owners, tiers, limits or AML duties | <https://docs.getanchor.co/docs/business-customer-kyb> | High |
| Statements | statement events exist; no endpoint found; transaction listing needs `accountId` | event types page; changelog April 2026 | Medium |
| Compliance page, FAQs | Anchor is a fintech, services are by partner banks licensed by the CBN; no licence number, no partner bank named (the "Licenses" link is empty); no certification (PCI, ISO) stated | <https://getanchor.co/company/compliance.html> | High |
| Privacy policy (dated 2022) | AML/CFT, KYC, fraud monitoring and reporting are processed as legal duties driven by law and "financial partners"; data shared with partner banks, regulators and law enforcement; kept while the service runs and **at least 5 years after last active use**; says nothing on what the partner must tell its own users | <https://getanchor.co/privacy-policy.html> sections 6.2, 7.1, 9.1 | High |
| Terms of Use (dated 2022) | partner warrants it holds all licences needed and must comply with law (s.12, 9.2, 15.5); partner must not serve sanctioned persons (OFAC, FATF lists) (s.5.1); Anchor "may" provide AML compliance services only if the partner subscribes (s.18.1) and shares its compliance policy before go-live (s.9.2); Anchor may reject transactions, suspend or end access (s.4, 11.4, 18.10); costs and dispute fees can be set off against the partner's settlement account (s.9.4); the partner indemnifies Anchor for its failure to comply with law (s.17); end users are "solely your customers" (s.13); Anchor may audit partner systems (s.18.6); **no duty to file suspicious reports, no prohibited-business list, nothing on escrow or gambling** | <https://getanchor.co/terms-and-conditions.html> | High that this is what the page says; 2022 date, and it contains a drafting leftover ("Intergiro"), so check the current version with Anchor (Q14, Q16, Q17) |

**What this means for the design:** (1) Anchor's own policy keeps data 5 years after last use, so our 7 year default (N11) is a superset. (2) The Terms put compliance responsibility on us, not on Anchor, which is why we are building our own monitoring, cases and reporting rather than assuming Anchor covers us; Q14 asks whether a subscription covers part of it. (3) Because there is no lien or restrict control, our wallet holds and restrictions are enforced locally by us; Anchor freeze is the only hard stop and it also blocks incoming money. (4) The 5 year retention and AML data sharing must be disclosed to our users: N20 and Task 14.

---

## 4. Design

### 4.1 User controls (suspend, reactivate, restrict, close)

**New state, separate from `is_active`.** `users.access_state` enum `active | restricted | suspended | closed` (default `active`), plus `access_reason_code`, `access_changed_at`, `access_changed_by`. We do not reuse `is_active`: account deletion flips it (`account_deletion_service.py:84,116`) and `cancel_deletion` would silently undo a suspension (audit D2). History is an append-only table `user_access_events` (who, when, from, to, reason code, internal note, notify flag, approval id, case id).

| State | Sign in | Money out (bills, gift cards, P2P, bank) | Money in | Sessions | Anchor account | User told |
|---|---|---|---|---|---|---|
| active | yes | yes (normal limits) | yes | normal | active | n/a |
| restricted | yes, sees banner | **blocked** (wallet spend lock with new reason `compliance`; 423 `ACCOUNT_RESTRICTED`) | yes, lands in the wallet | kept | not frozen (N3) | push + email unless suppressed (N5) |
| suspended | **no** (403 `ACCOUNT_SUSPENDED`, neutral message) | blocked (lock too, belt and braces for a straggler token) | blocked at Anchor by freeze (bounces to sender), unless compliance chooses "do not freeze" with a reason | **all revoked now** (`tokens_revoked_at`, Redis `revoke_all`, biometric key deleted, then `get_current_user` refuses) | **frozen** via Anchor API (N3) | push + email unless suppressed (N5); sign-in shows the neutral message |
| closed | no | no | no | revoked | frozen permanently (Anchor has no close API, spec `:174`) | yes, neutral |

- **Reason codes** (internal, picked from a list; `other` requires a note): `fraud_suspected`, `aml_alert`, `mule_activity`, `account_takeover`, `sanctions_match`, `law_enforcement_request`, `anchor_request`, `kyc_failure`, `customer_request`, `other`. The customer never sees the code.
- **Who and when**: every change stores actor, time, reason code, note, ip (audit log) and links to the alert or case that justified it. A restriction or suspension is requested by compliance or super admin with immediate effect (stopping harm is never delayed by approval); **lifting** one that was applied for an AML reason needs a second person's approval (maker-checker, N8).
- **Pending money**: a suspension does not recall anything already sent. In-flight bank transfers complete or fail at Anchor as normal; a refund still lands in the (locked) wallet. Money in a closed account is paid out to the customer's own verified bank account only through a finance request plus approval (name must match the BVN name) or held for authorities; this is a compliance decision recorded in the case.
- **Enforcement points** (all must be covered, and one test per path): `get_current_user` (`app/api/deps.py:223`) for suspended and closed; the wallet spend lock for restricted and suspended (`raise_if_spend_locked`, `wallet_service.py:354`, already called by bills, gift cards, P2P and bank); the P2P recipient lookup (suspended or closed users are not reachable, `p2p_recipient_service.py:104`); login, PIN login, biometric login and the planned "log in with face" (so a suspended user cannot mint a new token by any method); account deletion refuses while state is not `active` (a user under review cannot delete their account and its records).
- **Lifting**: `reactivate` clears the compliance lock and restores an `over_cap` lock if the balance still exceeds the tier cap (Review Focus 2), unfreezes at Anchor (needs the new `unfreeze_account` client method, probed in the sandbox first), and notifies.
- **Anchor sync**: a daily job compares local `suspended` users with Anchor's frozen flag and alerts on a mismatch (someone unfroze in the Anchor dashboard, or the freeze call failed). `account.frozen` and `account.unfrozen` webhooks get handlers that record the event and raise that alert; they never change local state by themselves.

### 4.2 Transaction controls

| Control | Design |
|---|---|
| Search and query everything | Extend `GET /admin/transactions` filters: amount range, direction, counterparty (bank account or user), device, ip, flagged, held, reference list, free text; saved per-user queries are out of scope. Needs the facts table below so the queries are indexed. Export to CSV (audited, `tx.export` permission). |
| Facts for monitoring | New side table `transaction_facts` (one row per transaction, written in the same database transaction as the money move): `direction` in or out, `counterparty_key` (`bank:<code>:<account>` or `user:<uuid>`), `counterparty_name`, `device_id`, `ip_address`, `app_build`. Indexed by `(counterparty_key, created_at)`, `device_id`, `ip_address`. A one-off backfill script derives the counterparty fields for existing rows from `meta`. A daily check counts transactions missing a facts row and alerts (catches a creation path someone forgot). We use a side table so the hot `transactions` table is not altered (today its only index is `(user_id, created_at)`, audit A5). |
| Hold before money leaves (pause) | A gate inside each money service, after the limits check and before any Anchor call or debit: `TransactionGate.check(user, rail, amount, counterparty_key)` returns `allow` or `hold` (stored restriction first, then only rules whose action is `hold`). A hold means **nothing was created or debited**: the user sees 423 `TRANSFER_UNDER_REVIEW` ("We are reviewing this transfer. Nothing has left your wallet."), a `transaction_holds` row records the fingerprint (user, rail, amount, counterparty key) and an alert goes to compliance. A reviewer **releases** (user is notified they may retry; the release is a one-time key good for 24 hours for exactly that fingerprint, PIN still required, Review Focus 5) or **blocks** (hold closed, user told only that the transfer cannot be completed; alert escalates to a case). The gate is one ordered checkpoint, shared with the customer's own protections (section 4.12): (1) stored restriction, suspension or watch-list hit, which holds or blocks and can never be skipped; (2) the customer's own step-up policy (Night Shield, Large amount check), which returns 428 `STEP_UP_REQUIRED` with the allowed methods and a one-time step-up token bound to the same fingerprint; (3) platform limits; (4) AML rules whose action is `hold` (and later `step_up`). We chose pause-and-retry over a deferred execution because executing a payment later on a user's behalf, without their PIN or idempotency key, is the riskiest thing we could build. |
| Hold on money already in a wallet | `wallet_holds` (amount, reason, case, placed by, expires optional, released by). **Available balance = balance minus active holds**; every debit path checks available balance (`anchor_money_service.py`, `anchor_bank_transfer_service.py`, `bill_service.py`, gift cards) through one helper `WalletService.available_balance(user_id)`. A partial hold stops exactly the disputed amount instead of locking a whole wallet. Enforcement is local only (Anchor has no lien or post-no-debit control, Q3). Placing and releasing need `funds.hold` (compliance, super admin); every hold is audited and listed on the user timeline. |
| Block | Blocking a payment = the `hold` outcome closed as blocked; blocking a person = restrict or suspend (4.1); blocking a recipient = internal watch list entry (4.7) that the gate checks. |
| Reverse or refund | Manual refund keeps today's rules plus the missing guards (audit D1): refuse `p2p_sent` and `p2p_received` (those go through the recall flow, 4.6), refuse a transaction that did not fail unless a `reason_code` says otherwise, amount cap, and above ₦50,000 needs a second approver (N8). A recipient-to-sender reversal of a P2P is a **forced reversal**: a compensating free book transfer initiated by us, only via the recall flow with compliance plus approval plus the T&C clause (N10, N17). |
| Flag and notes | `transaction_flags` (tx, flag type, reason, set by) and `admin_notes` (target type user, transaction, case, report; append only; author; body; internal only, never customer-visible). Flags show on lists and detail. |
| Timeline | `GET /admin/users/{id}/timeline` merges transactions, access events, holds, alerts (compliance only), notes, reports, KYC attempts, logins from `user_devices`, into one ordered list. |

### 4.3 Automated AML monitoring

**Engine.** A Celery beat task `aml.run_rules` every 5 minutes reads the transactions since a stored cursor plus per-user rolling windows, evaluates each enabled rule, and writes `aml_alerts`. Alerts are de-duplicated by `rule_code + user + window` so a busy user does not flood the queue. Modes in `aml_engine_mode`: `off | shadow | live`. In `shadow`, alerts are created and marked shadow, and no holds apply; staging runs 7 days in shadow before `live` (N6). Rules are classes with a pydantic params schema; rows in `aml_rules` hold `code`, `name`, `description`, `enabled`, `severity`, `action` (`alert` or `hold`), `params` JSON, `version`, `updated_by`. Thresholds are therefore data: editable by compliance through the admin screen, validated on write, every change audited (before and after), and threshold changes go through approval (N8). Changes take effect within 60 seconds (settings cache) and the screen says so. Baseline 5.5(b) asks thresholds to be documented and reviewed yearly: the tuning report (alerts by rule and outcome, false-positive rate) in Task 11 is that document.

**Starter rules** (all numbers are proposals for you and the compliance officer to tune; they live in the database):

| Code | Plain meaning | Default | Severity | Action | Data we need |
|---|---|---|---|---|---|
| R01 | **Velocity by count**: many outbound transfers quickly | 10 or more in 1 hour, or 30 or more in 24 hours | medium | alert | transactions |
| R02 | **Velocity by value**: using nearly the whole daily limit again and again | 90% or more of the daily limit on 3 or more of the last 7 days | medium | alert | transactions + limits settings |
| R03 | **Structuring**: several transfers just under a limit | 3 or more outbound transfers in 24 hours each between 90% and 100% of the per-transfer limit (₦90,000 to ₦100,000 for tiers 0 to 2) | medium | alert | transactions + limits |
| R04 | **Rapid in and out (pass-through)**: money arrives and almost all leaves quickly, repeatedly | inbound of ₦200,000 or more with 80% or more sent out within 60 minutes, 2 or more times in 7 days; **high** when 3 or more times and ₦500,000 or more | medium, high | alert; **hold** when high (N6) | transaction facts |
| R05 | **Many new recipients** | 5 or more first-time recipients (people or bank accounts) in 24 hours | medium | alert | transaction facts (counterparty key history) |
| R06 | **Dormant then active**: quiet for months, then big movement | no transaction for 90 days, then ₦100,000 or more within 24 hours of the first activity | medium | alert | transactions |
| R07 | **Large single amount** | one transfer or credit of ₦1,000,000 or more (medium); ₦3,000,000 or more (high); **hold** only when high AND outbound AND first-time recipient (N6) | medium, high | alert; hold on the high case | transactions + facts |
| R08 | **Repeated wrong PINs or failed face checks** (account takeover signal) | 3 or more PIN lockouts, or 5 failed face checks, in 7 days | high | alert | **new**: PIN lockout events are Redis counters only today (`pin_service.py:89-101`), so Task 7 adds a durable `security_events` row at lockout time |
| R09 | **Device or account sharing** | one device used by 3 or more different users in 30 days (high); one IP used by 5 or more different users in 24 hours (low, shared networks are common) | high, low | alert | **new**: `user_devices` and `transaction_facts` (needs the app header, N14) |
| R10 | **Name mismatch** | bank transfers to 3 or more different beneficiary names that share no name part with the sender's verified name in 7 days, total ₦200,000 or more | low | alert | facts (beneficiary name) + BVN name |
| R11 | **Many senders in** (collection account / mule pattern) | inbound from 10 or more different senders in 24 hours | medium | alert | inbound facts |
| R12 | **New account, big money** | account younger than 7 days with ₦50,000 or more out in 24 hours | low | alert | transactions |
| R13 | **Screening hit** | any match from the screening hook or the internal watch list | high | alert; hold (stored) | screening hook (Task 10) |
| R15 | **Protection switched off, then big transfer** | the customer turns off Night Shield, Large amount check or face login (or adds a new device) and sends ₦100,000 or more within 24 hours | medium | alert | **new**: `security_events` rows for setting changes and new devices (Task 7) |
| R14 | **System health** | transactions without a facts row; frozen mismatch with Anchor; engine cursor older than 15 minutes | high | alert to compliance + super admin | engine |

**Alert** (`aml_alerts`): id, rule, user, severity, status (`new`, `in_review`, `closed_false_positive`, `closed_no_action`, `escalated` to a case), shadow flag, context JSON (transaction references, sums, window), dedupe key, assigned to, due time from the SLA (N7), created and closed times, closing note. **Alert detail** shows, on one screen, the user's KYC summary, risk rating, wallet and recent transactions, previous alerts and cases (Baseline 5.5(a)(vi)). No alert is auto-closed in this build (the Baseline allows it only under strict conditions and notification to the CBN; we skip it).

**Customer risk rating** (Baseline 5.4): `users.aml_risk_rating` `low | medium | high` (default low), with history rows. It is raised to `high` by a sanctions or PEP flag or a confirmed case decision, set manually by compliance, and lowering it from `high` needs approval.

### 4.4 Case management

`alert -> case -> investigate -> decision`.

| Part | Design |
|---|---|
| Case (`aml_cases`) | `case_number` (`AML-2026-0001`), user, status `open | investigating | pending_decision | closed`, priority, source (`alert`, `manual`, `transfer_report`, `anchor_request`, `law_enforcement`), assigned to, opened by, SLA due time, decision, decision reason, `str_reference` (the goAML reference typed in after filing), `str_filed_at`, closed time, `retain_until` (N11). Linked alerts, transactions, reports. |
| Notes | `admin_notes` (append only, cannot be edited or deleted, author and time). |
| Attachments | `aml_case_attachments`: filename, mime, size, sha256, uploaded by, content encrypted in the database (N13). 5 MB max; PDF, PNG, JPG; size and type checked server-side. Download is an audited action. |
| Decision | one of `clear` (document why, Guidance 5.2.1 requires recording decisions not to file), `restrict`, `suspend`, `close_account`, `file_str`, `refer_to_anchor`, `refer_to_authorities`. A decision that restricts, suspends or closes **executes the matching 4.1 action** (so the effects, audit and approvals are the same), and `file_str` produces the STR data package (4.5). Closing a case records the outcome and feeds the tuning report. |
| Workflow | support can open a **referral** (a minimal ticket, no AML detail) that compliance can promote to a case; support never sees alerts or cases (tipping-off). Maker-checker applies to the decisions listed in N8. |
| Audit | every state change and view is an audit row; case notes and decisions are separately append only. |

### 4.5 Regulatory reporting prep

| Item | Design |
|---|---|
| STR data package | `GET /admin/aml/cases/{id}/str-export`: JSON plus a printable HTML summary with: reporting entity details (settings), subject (name, BVN masked, account number, KYC tier, address, date of birth, phone, email, as the compliance role's full-PII permission allows), the suspicion narrative (from the case notes), transactions (date, amount, direction, counterparty name and account, reference), alerts that triggered it, actions taken (holds, restrictions, freezes), and the timeline. **An STR is due within 24 hours of suspicion forming (section 3.1)**: the case view shows a countdown from the time the case was marked `suspicion_formed_at`. The goAML XML format needs the NFIU schema and a goAML registration, so v1 exports a structured package and the XML adapter is a follow-up once Q2 is answered. |
| CTR style export | `GET /admin/aml/reports/ctr?from=&to=`: every single movement of ₦5,000,000 or more, individuals ₦5,000,000, corporate ₦10,000,000 (we have only individuals), for compliance to judge applicability (section 3.1). |
| Management information | monthly summary (alerts by rule and outcome, case ageing, SLA breaches, holds, restrictions, approvals including break-glass uses, admin access review) for the compliance officer and for Anchor (Baseline 5.8(a)(ii), 5.9(a)(v)). |
| Retention | `retain_until` on cases, alerts, attachments; the audit log has no delete path (trigger blocks it); N11 default 7 years; nothing is purged by code in this build. A retention policy page is added to `docs/compliance/`. Existing BVN/NIN 5-year purge after anonymisation stays as is (`account_tasks.py:27`). |
| Screening | see 4.7. |

### 4.6 Erroneous transfer (recall) workflow

Today: report row + log line + resolve-with-note (audit A6). New flow, built on the existing `transfer_reports`:

1. **Report arrives** (existing endpoints). New: the reporter gets a push and email "We received your report and will update you" (new event); ops gets a queue entry with an SLA clock (N7: 4 business hours to first contact) and an email to the compliance mailbox instead of only a log line.
2. **Triage** (support or compliance): status `investigating`; notes; the screen shows both sides (sender, recipient, amount, time, whether the recipient's balance still holds the amount). Support may contact the reporter; support does **not** see AML data.
3. **Recipient contact**: compliance or support sends the recipient a canned notice (push and email, neutral wording: "A payment you received is being reviewed. Support will contact you.") and logs any phone call as a note. A suspicious-activity report is never disclosed.
4. **Hold where legal** (N10, N17): compliance may place a partial hold on the recipient's wallet for **exactly the disputed amount, never more** (`wallet_holds`, 4.2), only after confirming the transfer reached an unintended recipient and the funds are still there. No automatic hold (a false report must not be able to lock someone else's money). Every hold has a reason, a case, an expiry review date.
5. **Decision log** (`resolution_code`): `returned_by_recipient` (recipient sent it back using normal send, support links the return transaction), `no_action`, `refunded_by_us` (only where our own error), `forced_reversal` (compliance request + second approver + T&C clause, executes a compensating book transfer, recipient and sender notified), `referred_to_anchor`, `referred_to_authorities`, `duplicate`. The hold is released on any resolution. The reporter gets the outcome by push and email.
6. **Schema**: `transfer_reports` gains `status` values `open | investigating | awaiting_recipient | resolved`, `resolution_code`, `assigned_to`, `sla_due_at`, `case_id`, `hold_id`; existing columns and constraints stay.

### 4.7 Sanctions and PEP screening hook (default: hook only)

`ScreeningProvider` interface (`screen(name, dob, ids) -> list[Match]`), a `NoopScreeningProvider` (default) and an internal `watchlist_entries` table (name variants, account numbers, phone hashes, reason, added by, expiry) that the transaction gate and onboarding check (exact plus normalised name match; fuzzy matching is a follow-up with the real provider). `screening_results` stores every check (who, when, provider, outcome) as evidence for Baseline 5.3(a)(iv). A match raises R13, applies a stored hold, and opens a case. Onboarding call site: after BVN verification (`kyc_service.py`), behind a setting, default off.

### 4.8 Admin roles and security

**Roles** (`AdminRole` enum gains `compliance` and `finance`; today it has `superadmin`, `support`): super admin, compliance officer, support, finance.

**Permission matrix** (`R` = can request, needs approval; `A` = can approve someone else's request; blank = no). Permissions are strings enforced by `require_permission("...")` on every route, default deny.

| Permission | Super admin | Compliance | Support | Finance |
|---|---|---|---|---|
| view users (masked PII) | ✓ | ✓ | ✓ | |
| view full PII (email, phone, address; never BVN) | ✓ | ✓ | ✓ | |
| edit user name, email, phone (reason required) | ✓ | | ✓ | |
| restrict, suspend | ✓ | ✓ | | |
| reactivate, close account | A | R / A (not own) | | |
| view transactions, notes, flags | ✓ | ✓ | ✓ | ✓ |
| requery a transaction | ✓ | | ✓ | ✓ |
| hold, release, block a payment | ✓ | ✓ | | |
| hold funds in a wallet | ✓ | ✓ | | |
| trigger manual refund up to ₦50,000 | ✓ | | R | ✓ |
| manual refund above ₦50,000 | A | | | R / A (not own) |
| view and work alerts and cases, attachments | ✓ | ✓ | | |
| export STR / CTR data | ✓ | ✓ | | |
| view transfer reports, add notes, contact | ✓ | ✓ | ✓ | |
| hold funds or decide a recall | ✓ | ✓ | | |
| view settings and limits | ✓ | ✓ | | ✓ |
| change limits or AML thresholds | A | R | | R |
| edit rules and watch list | A | R | | |
| view Anchor ops (accounts, drifts, transfers, migrations) | ✓ | ✓ | ✓ | ✓ |
| retry transfer, acknowledge drift | ✓ | | | ✓ |
| manage admins (create, role, deactivate, reset 2FA) | ✓ (approval by a second super admin) | | | |
| view audit log (everyone sees their own actions) | ✓ | ✓ | | |
| view approvals inbox | ✓ | ✓ | ✓ (own) | ✓ |

**Two-factor login (mandatory).** TOTP (RFC 6238) with `pyotp`. First sign-in after a password check returns a limited session that can only enrol; enrolment shows the secret once (QR plus manual key), the admin confirms with a code, and 10 single-use recovery codes are shown once and stored hashed. The secret is encrypted with the existing app-level Fernet key. A used code cannot be replayed (last accepted time step stored). Five failed passwords or codes lock that account for 15 minutes (per account, in addition to today's per-IP limit). High-risk actions ask for a fresh code (step-up, valid 5 minutes). Resetting someone's 2FA needs a second super admin's approval.

**Sessions.** Idle timeout 30 minutes (down from 8 hours sliding), absolute 12 hours (`created_at` is already stored and never checked), at most 3 concurrent sessions, a per-admin session index so "sign out everywhere" and disabling an admin kill live sessions at once, CSRF token bound to the session. New `GET /admin/me` returns the signed-in admin, role and permissions so the front end can hide what the admin cannot do (server remains the authority).

**Audit log** (`admin_audit_log`, Baseline 5.9): append-only table with id, time, actor (id, email, role at the time), action (for example `user.suspend`), target type and id, before and after JSON (PII fields stored masked plus a short hash so an auditor holding the value can verify; no BVN ever), reason, approval id, ip, user agent, request id, `prev_hash`, `row_hash`. A database trigger raises an error on UPDATE, DELETE and TRUNCATE; inserts take an advisory lock so the hash chain stays linear; `GET /admin/audit-log/verify` recomputes the chain and reports the first break. The write happens in the same transaction as the action. Recorded: every admin write, logins, logouts and failures, 2FA events, approvals, setting changes, **views of user detail, alert detail and case** (not list pages), exports and attachment downloads. Today's log-only actions are moved into it (audit A1). Optional follow-up: copy the chain head hash off the server nightly.

**Maker-checker** (`admin_approvals`): action type, payload JSON (frozen when requested), requested by, status `pending | approved | rejected | expired | executed`, approver, decided at, expiry 24 hours, reason, `self_approved` flag. The server executes on approval, the approver must hold the approve permission and must differ from the requester, a changed payload is a new request, an approved request executes once. Break-glass (N2): super admin only, mandatory reason, `self_approved=true`, red in the audit log and the weekly report, setting `maker_checker_break_glass_enabled` default true until a second approver exists.

**Settings** (`app_settings` gets a write path): `AppSettingAdminService.set(key, value, actor, reason)` with a registry of editable keys, each with type, min, max and whether it needs approval; sets `updated_by`; writes audit before and after; invalidates the cache. The outbound limits (`outbound_limit_service.py:28-36`) and the manual refund threshold move from code constants to registered settings with the same defaults.

### 4.9 Notifications to users

New events in `NotificationEvent` (push and email, category `security` so they are always delivered): `account_restricted`, `account_suspended`, `account_reactivated`, `transfer_under_review`, `transfer_released`, `transfer_report_received`, `transfer_report_outcome`, `recipient_review_notice`. Draft copy (no dashes, never says why): restricted "We have limited some actions on your account. You can still receive money. Please contact support to continue."; suspended "Your account is on hold. Please contact support."; reactivated "Your account is active again."; under review "We are reviewing this transfer. Nothing has left your wallet."; released "Your transfer review is complete. You can try the transfer again within 24 hours."; report received "We received your report and will update you."; recipient notice "A payment you received is being reviewed. Support will contact you." Each admin action has a `notify` switch (default on); turning it off requires a reason and is audited (N5). The mobile app needs: handling for 403 `ACCOUNT_SUSPENDED`, 423 `ACCOUNT_RESTRICTED`, 423 `TRANSFER_UNDER_REVIEW` (messages, no crash, no "payment in doubt" screen: lesson from finding (h)), and the `X-Device-Id` header (N14).

### 4.10 Admin console screens (marketing app, `/platform-admin`, real endpoints only)

Design language: the console follows the app handoff (`Timpbills App.html`, 2026-12-09) where it applies to a desktop tool. Reading the bundle's colours (most used values, not pixels): primary `#5B3FE6` (today's console uses `#5A3FE8`, close), ink `#1D2939`, greys `#344054`, `#667085`, `#98A2B3`, page surface `#F5F6F8`, white cards with 16px radius, success `#067647`, pill-shaped primary buttons. FE-0 aligns `app/platform-admin/theme.ts` to these tokens (still desktop only, still inline styles) after opening the handoff in a browser to confirm spacing and component shapes; the admin does not copy phone-only layouts.

Foundation first (FE-0): extract shared components that every page now copy-pastes (confirm-with-reason modal, functional pagination, filter bar, tabs, data table, diff viewer, toast), an admin context loaded from `GET /admin/me`, a role gate, a global 401 handler (redirect to login with `?next=` honoured), real logout, the 2FA login and enrolment screens, `lib/admin-api.ts` generic helpers that keep the backend `message`, a vitest setup and a CI workflow (lint, type check, tests, build), and a lockfile fix (`npm ci` fails on main today).

| Screen | Backend it calls | Notes |
|---|---|---|
| Users (list) | `GET /admin/users` | add state column and filters (active, restricted, suspended, closed, risk rating) |
| User detail with timeline | `GET /admin/users/{id}`, `/timeline`, user control actions, notes, holds | controls need reason code, note, notify switch, shows approval pending banners |
| Transactions | `GET /admin/transactions` extended filters, detail, flag, notes, hold or release | all 18 types in filters and pills (today 9) |
| Holds | `GET/POST /admin/holds` | payment holds and wallet holds in one queue |
| AML alerts | `GET /admin/aml/alerts`, detail, assign, close, to case | compliance only; severity and SLA colours |
| Cases | `/admin/aml/cases` | notes, attachments, decision, STR export, countdown |
| Transfer reports | `GET /admin/transfer-reports` extended, actions | recall workflow of 4.6 |
| Refunds | existing plus approvals | threshold and approval state visible |
| Approvals inbox | `/admin/approvals` | approve or reject with reason; own requests |
| Anchor ops | the 5 Anchor GETs and 2 POSTs that have no screen today, plus freeze state | |
| Audit log | `/admin/audit-log`, `/verify` | filter by actor, action, target, date; before and after diff viewer; chain status |
| Settings and limits, rules | `/admin/settings`, `/admin/aml/rules` | edits create approval requests where required |
| Admins and roles | `/admin/admins` | create, role, deactivate, reset 2FA (approval) |

### 4.12 How the app's new security screens and products fit (UI handoff of 2026-12-09)

The handoff shows user-facing controls and products that touch AML. Status from `SCREEN-INVENTORY-2026-12-09.md`: Night Shield, Large amount check, Cards, Pockets, Escrow are **not built** and not in this plan's scope to build; Account limits, Statements and Log in with face are new or to check. This plan makes sure they plug in rather than conflict.

| App feature | What it is | How it fits |
|---|---|---|
| **Night Shield** and **Large amount check** | The customer sets hours and an amount (or just an amount); a transfer above it needs a face check (Dojah liveness exists for KYC) | A **customer-set step-up policy**, stored per user in a `user_security_settings` table owned by that feature. The checkpoint (4.2) reads it and answers 428 `STEP_UP_REQUIRED` until the check passes; a failed or skipped check simply means the payment does not proceed (no case, no hold). It is separate from admin holds: admin holds are stored facts the customer cannot change; the customer's policy can only add friction, and nobody can turn off an admin hold from the app. AML can use the same mechanism: an AML rule's action may be `step_up` (Baseline 5.5(a)(ii) names "enhanced verification" before a hold) once the face check exists (N18). Both need the same one-time step-up token bound to user, rail, amount and recipient (same pattern as the release key, Task 6b). |
| **Signals for monitoring** | Turning protections off, repeated failed face checks, a new device | Written as `security_events` rows (Task 7) so R08 and R15 can use them. Changing or disabling a protection is itself recorded. A suspended user cannot change them (login is blocked). |
| **Log in with face** | A third login method | Added to the suspended-user login refusal list (4.1) and to R08. |
| **Account limits** screen | Shows the customer's daily limits by tier | Limits move to database settings (Task 4), so the app must read them from the server instead of hardcoding (check the mobile code; if hardcoded, fixing it is part of Task 12). A restricted account shows a neutral line ("Some actions are limited, contact support"). |
| **Statements** | Customer statement | Built from our own transactions (Anchor documents statement events but no endpoint, Q13). The statement and balance show **available balance**; a hold shows only as a neutral "amount on hold, contact support" line when the action's notify switch is on (tipping-off safe: no reason is ever shown). |
| **Report issue** | The report button on transaction detail (two buttons today) | Feeds the existing transfer report (4.6): its reasons map to `wrong_person`, `wrong_amount`, `suspicious`, `other`; `suspicious` is triaged first. |
| **Escrow** (new product) | Buyer pays, we hold the money, buyer releases to the seller (fee 1%, max ₦2,000) | **Do not launch until a lawyer says whether holding buyers' money is a licensed activity and Anchor confirms (N19, Q17).** If it goes ahead, the AML treatment is: registered as its own rails in the checkpoint (`escrow_fund`, `escrow_release`), funds held in a separate Anchor sub-account or a clearly separate ledger account, never mixed with the wallet; the seller must be a verified Timpbills user before release (no payout to an unknown phone number); caps per escrow and per day that count toward the outbound daily total; every release passes the gate; disputes create wallet holds and a case; rules to add: many escrows between the same two users, fast fund and release cycles (layering), escrow between accounts that share a device or are younger than 7 days, large first-time escrow; escrow records kept as long as other AML records. |
| **Cards, Pockets, Betting, ePIN, cashback** | Virtual card (Anchor feasibility in progress), savings pockets, betting wallet funding, airtime PINs, cashback and referral rewards | Each new rail must register with the checkpoint and the facts table before launch. **Betting funding is a high-risk sector** (the Baseline asks for enhanced monitoring for elevated-risk sectors): extra rule thresholds and lower limits, and Anchor must confirm it is allowed (Q17). Cards need a freeze path wired to user suspension. Referral and cashback abuse (many accounts on one device) is already covered by R09. |

### 4.11 One-page AML controls summary for Anchor

`docs/compliance/aml-controls-summary.md` exists now as a **skeleton**: one row per control (what we monitor, who can act, how fast, retention, evidence, status). Every row starts at status "Planned" with no evidence and is completed at the end of the build with links to real staging captures, test names and screenshots. It must never claim a control that is not built and verified (Task 12).

---

## 5. File structure (new and changed)

| Area | Files |
|---|---|
| Models (new) | `app/db/models/admin_audit_log.py`, `admin_approval.py`, `admin_note.py`, `user_access_event.py`, `wallet_hold.py`, `transaction_hold.py`, `transaction_fact.py`, `transaction_flag.py`, `user_device.py`, `security_event.py`, `aml_rule.py`, `aml_alert.py`, `aml_case.py` (case, case-alert link, attachment), `watchlist_entry.py`, `screening_result.py`, `admin_totp.py` (secret, recovery codes) |
| Models (changed) | `admin_user.py` (roles, 2FA flags), `user.py` (`access_state` and reason columns, `aml_risk_rating`), `_enums.py` (`SpendLockReason.compliance`, new enums), `transfer_report.py`, `wallet.py` unchanged (holds are a separate table) |
| Services (new) | `app/services/admin_audit_service.py`, `admin_permissions.py`, `admin_totp_service.py`, `admin_approval_service.py`, `app_setting_admin_service.py`, `user_access_service.py`, `transaction_gate.py`, `wallet_hold_service.py`, `transaction_facts_service.py`, `aml/engine.py` and `aml/rules/*.py`, `aml/alert_service.py`, `aml/case_service.py`, `aml/str_export.py`, `aml/screening.py` |
| Services (changed) | `admin_session_store.py` (absolute cap, per-admin index, session-bound CSRF), `wallet_service.py` (available balance, compliance lock, unlock rules), `anchor_money_service.py`, `anchor_bank_transfer_service.py`, `bill_service.py`, `gift_card_service.py` (gate and holds), `outbound_limit_service.py` (limits from settings), `pin_service.py` (lockout event), `transfer_report_service.py`, `account_deletion_service.py` (refuse when not active), `notification_service.py` (new events), `app/integrations/anchor/client.py` (`unfreeze_account`), `anchor_events.py` (frozen handlers) |
| API (new or changed) | `app/api/deps.py` (`require_permission`, state check), `app/api/v1/endpoints/admin.py` (split: `admin_users.py`, `admin_transactions.py`, `admin_aml.py`, `admin_security.py`, `admin_settings.py` to keep files focused), `admin_auth.py` |
| Workers | `app/workers/tasks/aml_tasks.py`, beat entries in `app/workers/celery_app.py` |
| Scripts | `scripts/backfill_transaction_facts.py` (dry run default, `--apply`), `scripts/create_admin.py` (first super admin still by script; 2FA enrolment forced at first login) |
| Migrations | one or two per PR, `alembic/versions/20261211NNNN_*.py` onward |
| Docs | `docs/sop/2026-12-1x-aml-*.md`, `docs/fe-integration-guide-admin-security.md`, `-user-controls.md`, `-aml.md`, `-settings.md`, `docs/compliance/aml-controls-summary.md`, `docs/compliance/retention-policy.md`, captures under `docs/fe-integration-captures/aml-admin-staging/` |
| Marketing repo | `app/platform-admin/**` new pages and shared components, `lib/admin-api.ts`, `.github/workflows/ci.yml`, vitest config |

---

## 6. Tasks (ordered, small PRs)

Sizes: S under a day of build time, M one to two days, L three or more. **Opus review** marks security-critical work (auth, money, permissions, tipping-off) where the whole-diff review should run on the most capable model; everything else gets the routine Sonnet reviews. Each backend PR: branch off `origin/develop` in a worktree, rebase and re-chain the migration to the current head before merge, CI green, then wait for Adebayo's "merge". Parallel PRs touch different files; two builders never edit the same file, and migrations are re-chained at merge time.

### Task 0: Fix the manual refund guards now (PR 0, `fix/admin-refund-guards`, size S)

Small and urgent: audit D1 is live today on staging and in prod code.

**Files:** Modify `app/api/v1/endpoints/admin.py:113-286`; Test `tests/api/test_admin_refunds.py`.

**Interfaces:** Produces new 409 codes `USE_RECALL_FLOW` (for `p2p_sent`, `p2p_received`) and 409 `TRANSACTION_NOT_FAILED` unless the body carries `allow_non_failed: true` and the reason is at least 20 characters.

- [ ] Failing tests: `test_refund_p2p_sent_rejected`, `test_refund_p2p_received_rejected`, `test_refund_success_tx_requires_flag`, `test_refund_failed_tx_still_works`.
- [ ] Implement the guards beside the existing type guards (`admin.py:160-203`).
- [ ] Opus review: not needed (small); lead reads the diff.
- [ ] SOP `docs/sop/2026-12-10-admin-refund-guards.md`.

### Task 1: Audit log (PR 1, `feature/aml-audit-log`, size M, **Opus review**)

**Files:** Create `app/db/models/admin_audit_log.py`, `app/services/admin_audit_service.py`, migration `20261211NNNN_admin_audit_log.py` (table, indexes on `occurred_at`, `actor_admin_id`, `(target_type, target_id)`, update/delete/truncate-blocking trigger); Modify every admin write handler (`admin.py` routes 1, 2, 7, 15, 16, 18, 20), `admin_auth.py` (login, logout, failures), user detail GET; Test `tests/services/test_admin_audit_service.py`, `tests/api/test_admin_audit_log.py`, `tests/pg/test_admin_audit_trigger.py` (Postgres only).

**Interfaces:**
- Produces `AdminAuditService.record(db, *, actor: AdminUser | None, action: str, target_type: str | None, target_id: str | None, before: dict | None, after: dict | None, reason: str | None = None, approval_id: UUID | None = None, request: Request | None = None) -> AdminAuditLog` (adds to the caller's session, does not commit).
- Produces `AdminAuditService.verify_chain(db, limit: int | None = None) -> ChainReport(ok: bool, first_break_id: int | None, checked: int)`.
- Produces `GET /admin/audit-log?actor=&action=&target_type=&target_id=&from=&to=&limit=&offset=` and `GET /admin/audit-log/verify`.
- PII masking helper `mask_for_audit(field: str, value: str) -> str` (email `a***@d***.com`, phone last 3 digits, plus 6 character sha256 prefix); BVN and NIN fields are never passed in (test asserts).

- [ ] Tests: `test_every_admin_write_route_writes_audit_row` (iterates write routes with a fixture table of valid calls), `test_audit_failure_rolls_back_action` (patch `record` to raise, assert the user row unchanged), `test_chain_detects_tamper`, `test_before_after_masks_pii`, `test_login_failure_recorded`, Postgres `test_trigger_blocks_update_delete_truncate`, `test_concurrent_inserts_keep_linear_chain`.
- [ ] Implement table, trigger, advisory-lock chain, service, wire existing routes, verify endpoint.
- [ ] Migration round trip on a scratch Postgres.
- [ ] SOP, checklist ticks, FE guide part for audit log from staging captures.

### Task 2: Roles and permissions (PR 2, `feature/aml-admin-rbac`, size M, **Opus review**)

**Files:** Modify `app/db/models/admin_user.py` (enum gains `compliance`, `finance`; migration), `app/api/deps.py` (new `require_permission`), all admin routes; Create `app/services/admin_permissions.py`; endpoints `GET /admin/me`, `GET/POST /admin/admins`, `PATCH /admin/admins/{id}` (role, active), new file `app/api/v1/endpoints/admin_security.py`; Test `tests/api/test_admin_permissions.py`.

**Interfaces:**
- Produces `PERMISSIONS: dict[AdminRole, frozenset[str]]` (the matrix in 4.8) and `require_permission(name: str) -> Depends` that returns the `AdminUser` (403 `ADMIN_FORBIDDEN` with the permission name) and records denials in the audit log.
- Produces `GET /admin/me -> {admin: {id, email, full_name, role}, permissions: [str], mfa_enrolled: bool}`.

- [ ] Tests: `test_every_admin_route_declares_a_permission` (walks `app.routes` under `/admin`, allow-list only login, logout, 2FA enrolment; **Review Focus 1**), one parametrised `test_role_matrix` that calls a representative route per permission as each role, `test_support_cannot_trigger_refund`, `test_role_change_is_audited`, `test_cannot_deactivate_last_super_admin`.
- [ ] Implement matrix and dependency; assign permissions to all 22 existing routes.
- [ ] Existing admins keep `superadmin`; document in the SOP how to set a compliance, support or finance role.
- [ ] FE guide `docs/fe-integration-guide-admin-security.md` (me, admins, 403 shape) from captures.

### Task 3: Two-factor login and sessions (PR 3, `feature/aml-admin-2fa-sessions`, size L, **Opus review**)

**Files:** Add dependency `pyotp` to `pyproject.toml` and `poetry.lock`; Create `app/db/models/admin_totp.py`, `app/services/admin_totp_service.py`, migration; Modify `admin_auth.py`, `admin_session_store.py`, `deps.py`, `config.py` (idle, absolute, max sessions, lockout settings); Test `tests/services/test_admin_totp_service.py`, `tests/api/test_admin_login_2fa.py`, `tests/services/test_admin_session_store.py`.

**Interfaces:**
- `POST /admin/login` returns either `{status: "mfa_enrol_required", enrol_token}`, `{status: "mfa_required", challenge_token}`, or the existing session after `POST /admin/login/2fa {challenge_token, code | recovery_code}`.
- `POST /admin/2fa/enrol/start` returns `{secret, otpauth_uri}` once; `POST /admin/2fa/enrol/confirm {code}` returns `{recovery_codes: [10 strings]}` once.
- `AdminSessionStore.create(admin_id, role, mfa_at)`, `revoke_all(admin_id)`, `get(sid)` enforcing idle 1800 s and absolute 43200 s, max 3 sessions (oldest evicted).
- `require_step_up(max_age_seconds: int = 300)` dependency for high-risk routes (used from Task 4 on).

- [ ] Tests: `test_valid_code_logs_in`, `test_code_replay_rejected`, `test_recovery_code_single_use`, `test_five_failures_lock_15_minutes`, `test_login_without_enrolment_only_reaches_enrol`, `test_idle_timeout`, `test_absolute_timeout`, `test_fourth_session_evicts_oldest`, `test_disable_admin_kills_sessions`, `test_secret_encrypted_at_rest`, `test_csrf_bound_to_session`.
- [ ] Implement; first sign-in of every existing admin forces enrolment (no bypass flag in production; a test-only flag exists in the fake config).
- [ ] Time-based tests use an injectable clock, no sleeping.

### Task 4: Settings write path and approvals (PR 4, `feature/aml-approvals-settings`, size L, **Opus review**)

**Files:** Create `app/db/models/admin_approval.py`, `app/services/admin_approval_service.py`, `app/services/app_setting_admin_service.py`, migration; Modify `outbound_limit_service.py` (limits and thresholds read from settings with current defaults), `admin.py` manual refund (threshold, request path); endpoints `GET/POST /admin/approvals`, `POST /admin/approvals/{id}/approve|reject`, `GET /admin/settings`, `PUT /admin/settings/{key}`; Test `tests/services/test_admin_approval_service.py`, `tests/api/test_admin_settings.py`, `tests/services/test_outbound_limits_from_settings.py`.

**Interfaces:**
- `AdminApprovalService.request(db, *, actor, action_type: str, payload: dict, reason: str) -> AdminApproval`; `approve(db, *, approver, approval_id, reason) -> AdminApproval` (executes through a registry `EXECUTORS: dict[str, Callable[[Session, AdminApproval], None]]`); `reject(...)`; expiry sweep task.
- `AppSettingAdminService.set(db, *, actor, key, value, reason) -> SettingChange | AdminApproval` (returns an approval when the key requires one); registry `EDITABLE_SETTINGS: dict[str, SettingSpec(type, min, max, needs_approval)]`.
- Registered keys at launch: `outbound_limit_per_tx_tier0_2`, `outbound_limit_per_day_tier0_2`, `outbound_limit_per_tx_tier3`, `outbound_limit_per_day_tier3`, `refund_approval_threshold` (₦50,000), `maker_checker_break_glass_enabled`, `aml_engine_mode`, `aml_sla_*`.

- [ ] Tests (**Review Focus 3**): `test_requester_cannot_approve_own`, `test_approve_twice_executes_once`, `test_expired_request_cannot_be_approved`, `test_payload_change_requires_new_request`, `test_approver_needs_permission`, `test_break_glass_flagged_and_audited`, `test_break_glass_disabled_blocks_self_approval`, `test_limit_change_takes_effect_after_approval_within_cache_ttl`, `test_refund_over_threshold_creates_request`, `test_invalid_setting_value_rejected_at_write`.
- [ ] Implement; outbound limits read through `AppSettingService(ttl_seconds=60)`; defaults identical to today's constants (existing tests must still pass).
- [ ] Break-glass weekly report line added to the approvals list endpoint (`?self_approved=true`).

### Task 5: User access states (PR 5a `feature/aml-user-access-state`, size L, **Opus review**; PR 5b `feature/aml-anchor-freeze`, size M, **Opus review**)

PR 5a **Files:** Create `app/db/models/user_access_event.py`, `app/services/user_access_service.py`, migration (`users.access_state` and reason columns, `SpendLockReason.compliance`); Modify `deps.py:223` (suspended, closed refused: 403 `ACCOUNT_SUSPENDED`), `auth_service.py`, `pin_service.py`, `biometric_service.py` (login refusals), `wallet_service.py` (compliance lock, available balance helper stub, unlock rules), `p2p_recipient_service.py:104`, `account_deletion_service.py` (refuse unless active), `notification_service.py`; endpoints `POST /admin/users/{id}/restrict|suspend|reactivate|close|revoke-sessions`; Test `tests/services/test_user_access_service.py`, `tests/api/test_admin_user_controls.py`.

**Interfaces:** `UserAccessService.restrict(db, *, actor, user_id, reason_code, note, notify: bool, case_id=None) -> UserAccessEvent`; `suspend(...)` (revokes sessions, locks wallet); `reactivate(...)` (requires an approved `AdminApproval` when the prior state came from an AML reason code); `close(...)`; `lift_compliance_lock(db, user_id)` restores `over_cap` when due.

- [ ] Tests (**Review Focus 2**): `test_restricted_user_cannot_buy_bill_gift_card_p2p_bank` (one per path), `test_restricted_user_still_receives_inbound`, `test_suspended_user_login_refused_all_three_methods`, `test_suspended_tokens_revoked_immediately`, `test_over_cap_lock_survives_compliance_unlock`, `test_unlock_restores_over_cap_when_balance_still_high`, `test_kyc_upgrade_does_not_clear_compliance_lock`, `test_cancel_deletion_does_not_reactivate_suspended`, `test_deletion_refused_when_not_active`, `test_reactivate_after_aml_needs_approval`, `test_notify_false_requires_reason`, `test_customer_response_has_no_aml_words`.
- [ ] Implement; error codes `ACCOUNT_RESTRICTED` (423), `ACCOUNT_SUSPENDED` (403).

PR 5b **Files:** Modify `app/integrations/anchor/client.py` (`unfreeze_account`), `fake.py`, `anchor_events.py` (`account.frozen|unfrozen|closed` handlers record and alert, never change state), `account_tasks.py` (daily frozen-state reconcile); Test `tests/integrations/test_anchor_unfreeze.py`, `tests/services/test_anchor_frozen_reconcile.py`.

- [ ] Step 0: probe the Anchor sandbox for unfreeze (documented body in the API notes, reasons beyond FRAUD undocumented), save the real request and response shape to `docs/research/anchor-sandbox-freeze-unfreeze.md` (never invent the shape).
- [ ] Suspend calls freeze with reason `FRAUD` for `fraud_suspected` and `mule_activity`, `OTHER` for the rest; failure to freeze leaves the user suspended locally and raises an alert (never blocks the stop).
- [ ] Tests: `test_suspend_freezes_at_anchor`, `test_freeze_failure_still_suspends_and_alerts`, `test_reactivate_unfreezes`, `test_reconcile_flags_mismatch`, `test_unfrozen_webhook_alerts_not_changes_state`.

### Task 6: Transaction controls and facts (PR 6a `feature/aml-transaction-facts`, size M; PR 6b `feature/aml-transaction-holds`, size L, **Opus review**)

PR 6a **Files:** Create `app/db/models/transaction_fact.py`, `user_device.py`, `app/services/transaction_facts_service.py`, migration, `scripts/backfill_transaction_facts.py`; Modify the transaction creation sites in `anchor_money_service.py`, `anchor_bank_transfer_service.py`, `anchor_inbound_service.py`, `bill_service.py`, `gift_card_service.py` to write a facts row in the same database transaction, `app/middleware` (read `X-Device-Id` and client ip into request state); Test `tests/services/test_transaction_facts_service.py`, `tests/scripts/test_backfill_transaction_facts.py`.

- [ ] Tests: `test_p2p_bank_inbound_write_facts`, `test_facts_failure_does_not_lose_money_move_consistency` (facts and tx commit or roll back together), `test_backfill_dry_run_changes_nothing`, `test_backfill_counts_only_no_pii_in_output`, `test_missing_facts_check_counts_gap`.
- [ ] Extended search filters and CSV export on `GET /admin/transactions` (indexed on facts), all 18 types.

PR 6b **Files:** Create `app/db/models/wallet_hold.py`, `transaction_hold.py`, `transaction_flag.py`, `admin_note.py`, `app/services/transaction_gate.py`, `wallet_hold_service.py`, migration; Modify the five money services to call the gate and use `available_balance`; endpoints `GET/POST /admin/holds`, `POST /admin/holds/{id}/release|block`, `POST /admin/wallet-holds`, `DELETE /admin/wallet-holds/{id}`, `POST /admin/transactions/{ref}/flag`, `POST /admin/notes`, `GET /admin/users/{id}/timeline`; Test `tests/services/test_transaction_gate.py`, `tests/services/test_wallet_holds.py`, `tests/pg/test_wallet_hold_concurrency.py`.

**Interfaces:** `TransactionGate.check(db, *, user_id, rail: str, amount: Decimal, counterparty_key: str | None, release_key: str | None, step_up_token: str | None = None) -> GateDecision(outcome: "allow" | "hold" | "step_up", hold_id: UUID | None, methods: list[str] = [])` (`step_up` is returned only when a customer policy or a rule with action `step_up` exists; until the face check feature ships no policy exists, so no payment is ever answered `step_up` and the extension point is covered by one unit test with a fake policy); `StepUpPolicyProvider` protocol `required(db, user_id, rail, amount, now) -> list[str]` implemented later by the Night Shield feature; `WalletService.available_balance(user_id) -> Decimal`; release key is an opaque token stored hashed, bound to (user, rail, amount, counterparty key), single use, 24 hour expiry.

- [ ] Tests (**Review Focus 5**): `test_release_key_only_for_same_fingerprint`, `test_release_key_single_use`, `test_release_key_expires`, `test_hold_creates_no_transaction_and_no_debit`, `test_gate_error_allows_payment_and_alerts`, `test_wallet_hold_reduces_available_balance_on_every_rail`, `test_partial_hold_leaves_rest_spendable`, `test_hold_cannot_exceed_balance`, `test_concurrent_spend_and_hold_never_overdraws` (Postgres).
- [ ] Test `test_step_up_token_bound_to_fingerprint_single_use` and `test_admin_hold_beats_customer_step_up` (a customer cannot pass a held payment by completing a face check).
- [ ] Mobile: map `TRANSFER_UNDER_REVIEW`, `ACCOUNT_RESTRICTED`, `ACCOUNT_SUSPENDED` to calm screens (Task 12).

### Task 7: Monitoring engine and alerts (PR 7, `feature/aml-monitoring-engine`, size L, **Opus review**: runs on every transaction and can hold payments)

**Files:** Create `app/db/models/aml_rule.py`, `aml_alert.py`, `security_event.py`, `app/services/aml/engine.py`, `app/services/aml/rules/` (one module per rule family: velocity, structuring, pass_through, recipients, dormant, large, pin, device, name_mismatch, health), `app/services/aml/alert_service.py`, `app/workers/tasks/aml_tasks.py`, migration seeding the 14 rules and default thresholds; Modify `pin_service.py` (write a `security_events` row at lockout; the same table later records face-check failures, protection changes and new devices for R08 and R15), `celery_app.py` (beat every 5 minutes); endpoints `GET/PUT /admin/aml/rules`, `GET /admin/aml/alerts`, `GET /admin/aml/alerts/{id}`, `PATCH /admin/aml/alerts/{id}`, `POST /admin/aml/alerts/{id}/to-case`; Test `tests/services/aml/test_rule_*.py` (one file per family), `tests/services/aml/test_engine.py`, `tests/api/test_admin_aml_alerts.py`.

**Interfaces:** `Rule` base class with `code`, `params_model: type[BaseModel]`, `evaluate(db, window) -> Iterable[AlertCandidate]`; `AlertService.raise_alert(db, candidate, shadow: bool) -> AmlAlert` (dedupe key unique); engine cursor in `app_settings`.

- [ ] Tests `test_r15_fires_when_protection_off_then_100k_within_24h` and `test_r08_counts_failed_face_checks` (fixture rows, the face check feature itself is not built here).
- [ ] Per rule, tests with fixture data at, just under and just over the default threshold: `test_r03_fires_at_three_transfers_in_90_to_100_percent_band`, `test_r04_high_when_three_repeats_and_500k`, etc.
- [ ] Engine tests: `test_shadow_mode_creates_shadow_alerts_and_no_holds`, `test_dedupe_one_alert_per_window`, `test_engine_idempotent_on_rerun`, `test_threshold_edit_changes_next_run`, `test_off_mode_does_nothing`, `test_invalid_params_rejected`.
- [ ] Alerts visible only to `alerts.view` roles (`test_support_cannot_see_alerts`, `test_alert_never_in_customer_apis`).
- [ ] Seven day shadow run on staging with seeded test users before `aml_engine_mode=live`; results recorded in the SOP.

### Task 8: Cases, notes, attachments, risk rating (PR 8, `feature/aml-cases`, size L, **Opus review**: tipping-off and sensitive files)

**Files:** Create `app/db/models/aml_case.py`, `app/services/aml/case_service.py`, migration; endpoints under `/admin/aml/cases`; risk rating columns and history; Test `tests/services/aml/test_case_service.py`, `tests/api/test_admin_cases.py`, `tests/api/test_no_tipping_off.py`.

**Interfaces:** `CaseService.open(db, *, actor, user_id, source, alert_ids=[], note) -> AmlCase`; `add_note`, `attach(db, *, actor, case_id, filename, mime, data: bytes)` (encrypts, sha256, size and type checks), `decide(db, *, actor, case_id, decision, reason, notify: bool)` (calls `UserAccessService` for restrict, suspend, close, so approvals and audit apply unchanged); `mark_suspicion_formed(case_id)` starts the 24 hour STR clock.

- [ ] Tests: `test_notes_cannot_be_edited_or_deleted`, `test_attachment_wrong_type_or_over_5mb_rejected`, `test_attachment_encrypted_at_rest`, `test_download_is_audited`, `test_decision_suspend_runs_user_access_service`, `test_clear_decision_requires_reason`, `test_support_has_no_case_access`, and `test_no_tipping_off`: scans every customer-facing notification template, email template and customer error code for the words aml, alert, case, str, suspicion, investigation, laundering, report to the nfiu.
- [ ] Customer risk rating: `test_lowering_high_rating_needs_approval`.

### Task 9: Erroneous transfer recall (PR 9, `feature/aml-transfer-recall`, size M)

**Files:** Modify `app/db/models/transfer_report.py` + migration (new columns and statuses), `transfer_report_service.py` (notify reporter, SLA, email to compliance mailbox), `admin.py` transfer-report routes; endpoints `POST /admin/transfer-reports/{id}/status`, `/contact-recipient`, `/hold`, `/decision`; Test `tests/api/test_admin_transfer_reports.py` (extend), `tests/services/test_recall_flow.py`.

- [ ] Tests: `test_report_notifies_reporter_and_compliance`, `test_hold_limited_to_disputed_amount`, `test_hold_requires_compliance_role`, `test_no_automatic_hold_on_open`, `test_forced_reversal_needs_approval_and_executes_once`, `test_resolution_releases_hold_and_notifies_outcome`, `test_sla_overdue_flagged`, `test_recipient_notice_has_no_aml_words`.
- [ ] The forced reversal reuses the P2P book-transfer path in the reverse direction; if Anchor's answer to Q8 gives a better route, swap the executor only.

### Task 10: Screening hook and watch list (PR 10, `feature/aml-screening-hook`, size S to M)

**Files:** Create `app/db/models/watchlist_entry.py`, `screening_result.py`, `app/services/aml/screening.py`, migration; endpoints `GET/POST /admin/aml/watchlist`; hook call in `kyc_service.py` after BVN verification (setting `aml_screening_enabled`, default false) and a gate check against the watch list; Test `tests/services/aml/test_screening.py`.

**Interfaces:** `ScreeningProvider.screen(name: str, dob: date | None, ids: dict[str, str]) -> list[ScreeningMatch]`; `NoopScreeningProvider`; `get_provider() -> ScreeningProvider` from a setting.

- [ ] Tests: `test_noop_provider_returns_no_matches_and_logs_result`, `test_watchlist_hit_raises_r13_and_holds`, `test_expired_entry_ignored`, `test_watchlist_edit_needs_approval`.

### Task 11: Reporting and retention (PR 11, `feature/aml-reporting`, size M)

**Files:** Create `app/services/aml/str_export.py`, `app/services/aml/management_report.py`; endpoints `GET /admin/aml/cases/{id}/str-export`, `GET /admin/aml/reports/ctr`, `GET /admin/aml/reports/summary?month=`; `docs/compliance/retention-policy.md`; Test `tests/services/aml/test_str_export.py`, `tests/api/test_aml_reports.py`.

- [ ] Tests: `test_str_export_contains_subject_transactions_alerts_actions_and_masks_bvn`, `test_export_is_audited_and_needs_permission`, `test_ctr_export_boundary_at_5_000_000`, `test_summary_counts_by_rule_and_outcome`, `test_summary_lists_break_glass_uses`.

### Task 12: Mobile support (timpbills `main`, size S)

- [ ] `X-Device-Id` header (random UUID at install, secure storage) added in the existing version interceptor (`lib/core/network/app_version_interceptor.dart`); map the three new error codes and the new push events to calm screens (no "payment in doubt" wording); read limits from the server on the Account limits screen if they are hardcoded; show available balance and the neutral restricted and on-hold lines; Report issue button decision (one button, real report sheet) is already queued from phase 5; flutter analyze and touched tests only. Pull first; never commit the unrelated `*.g.dart` churn. Goes to `main` after the backend PRs are open (project rule).

### Task 14: Privacy notice and consent wording (docs plus app copy, size S, **Adebayo and his lawyer own the text**)

- [ ] Draft in plain words, for the lawyer to correct: what we collect for AML (BVN, ID, transactions, device), that we check and monitor, that data is shared with Anchor, its partner banks, regulators and law enforcement, that records are kept at least 5 years after last use even after account deletion, that some actions can be limited or paused for review, and how to contact support (never wording that discloses a suspicion). Save as `docs/compliance/privacy-notice-aml-draft.md`.
- [ ] After approval: the sign-up and "Terms and privacy" screens link to it (mobile, small), and the account deletion confirmation screen states the retention. No behaviour change in the backend.
- [ ] Terms and Conditions clauses from N17 go in the same lawyer review.

### Tasks FE-0 to FE-6: marketing repo (`innocent98/timpbills-marketijng`, branches to `main`)

Each FE PR starts only when its backend PRs are merged and deployed on staging, and is built against the real endpoints (no mock data, no invented payloads; types come from the live captures in the FE guides).

- [ ] **FE-0 foundation** (`feature/admin-foundation`, M): fix the lockfile so `npm ci` passes, add vitest, a `typecheck` script, `.github/workflows/ci.yml` (lint, type check, tests, build; path filter skips docs-only); shared components; admin context from `GET /admin/me`; role gate; 401 handler and `?next=`; real logout; 2FA login and enrolment screens; unmocked pagination, filter bar, tabs, confirm-with-reason modal, diff viewer, toast. Tests for the hooks, the role gate and the modal.
- [ ] **FE-1** audit log, admins and roles, approvals inbox (`feature/admin-security-screens`, M).
- [ ] **FE-2** users list and detail with timeline and the control actions (`feature/admin-user-controls`, L).
- [ ] **FE-3** transactions filters, flags, notes, holds queue (`feature/admin-transactions-holds`, M).
- [ ] **FE-4** alerts and cases (`feature/admin-aml-screens`, L).
- [ ] **FE-5** transfer reports (recall), refunds with approvals, Anchor ops (the 9 endpoints with no screen) (`feature/admin-reports-anchor`, M).
- [ ] **FE-6** settings, limits, rules (`feature/admin-settings`, S to M).

### Task 13: Staging proof, FE guides, SOPs, controls summary (`docs/aml-admin-evidence`, size M)

- [ ] With N15 approved: create two staging test admins (script, credentials in the gitignored secrets file), run each journey end to end against live staging and save request and response bodies under `docs/fe-integration-captures/aml-admin-staging/`: sign in with 2FA, role denials, restrict, suspend (with a sandbox Anchor freeze), reactivate through approval, payment hold and release, wallet hold, alert from a deliberately triggered rule (shadow then live), case to decision to STR export, transfer report to recall decision, limit change through approval, audit log verify.
- [ ] Write `docs/fe-integration-guide-admin-security.md`, `-user-controls.md`, `-aml.md`, `-settings.md` with every payload, status code and error string copied from those captures, field-nesting traps, state machines, UX consequences, and a verification table marking each behaviour verified-live or not. Anything that could not be exercised live (for example a real NIP failure, a real STR filing) is labelled inline with why and where the shape came from.
- [ ] Complete `docs/compliance/aml-controls-summary.md` row by row with links to captures, tests and screenshots; rows that are not verified stay "Planned" or "Partial" honestly.
- [ ] SOP per PR, checklist ticks (the AML section is added to the master checklist by this docs PR and ticked as each PR lands), update the existing SOPs this work changes (limits, refunds, deletion, transfer reports).
- [ ] Browser pass of every new admin screen on staging (desktop width), mobile simulator pass for the three new error screens.

### Build order and parallelism

```
PR0 (refund guards) ---------------------------------------+
PR1 audit log -> PR2 RBAC -> PR3 2FA+sessions --+           |
                              |                 +-> PR4 approvals+settings
                              +-------------------+
PR4 -> PR5a user states -> PR5b Anchor freeze        (FE-0 can start after PR2/PR3 are on staging)
PR4 -> PR6a facts -> PR6b holds                      (PR5a and PR6a can run in parallel: different files)
PR6a + PR6b -> PR7 engine/alerts -> PR8 cases -> PR9 recall
PR10 screening and PR11 reporting after PR8; Task 12 mobile any time after PR5a
FE-1 after PR4, FE-2 after PR5a/b, FE-3 after PR6b, FE-4 after PR8, FE-5 after PR9, FE-6 after PR7
Task 13 last (evidence and controls summary)
```

Two to three builders at once at most: builder A on the security spine (PR1 to PR4), builder B on user and transaction controls starting at PR5a once PR2 is merged (PR6a can start earlier, it needs only PR1), builder C on the marketing repo starting with FE-0 after PR2 and PR3 are on staging. The lead re-chains migrations at merge time.

**Security-critical flags for the lead (where an Opus review is warranted):** Task 1 (audit tamper evidence and atomicity), Task 2 (permissions, default deny), Task 3 (2FA, sessions), Task 4 (approvals, settings that change limits), Task 5a and 5b (user lock and the Anchor freeze, wallet lock reasons), Task 6b (holds, money paths, concurrency), Task 7 (engine on every transaction, can hold payments), Task 8 (tipping-off, attachments). Routine reviews are enough for Tasks 0, 6a, 9, 10, 11, 12 and the FE PRs, plus one whole-diff Opus review per PR.

### Rollout (staging only, nothing parked behind production)

All of it is built and proven on staging. Engine mode starts at `shadow` and is moved to `live` on staging after the seven day run. When Adebayo later chooses a production release, the settings rows and the first super admin are created by script on his word, the engine starts in `shadow` there too, and `live` follows the same rule. Rollback for any PR is revert plus the migration downgrade; `aml_engine_mode=off` stops monitoring instantly, and a user in a wrong state is reactivated through the normal approval (or break-glass) path.

## 7. Follow-ups (known, not in this build)

Business customers (KYB, directors and owners checks, corporate ₦10,000,000 threshold) if N21 changes; Escrow AML build if N19 clears; card freeze wiring and pocket and betting rails when those products are planned; goAML XML adapter after Q2; a real screening provider after Q6; automated closure of low-risk alerts (Baseline allows it only with CBN notification); network and ring analysis; KYC refresh scheduling after Q7; nightly off-box copy of the audit chain head; IP allow-list for admins; a one-page vendor policy and T&C clauses (Adebayo's, N17); CBN notification of AML tools in use (Baseline 5.2(b)(ii)) if Q11 says it applies.

## 8. Self-review

- **Spec coverage:** items (1) to (11) of the brief map to 4.1 and Task 5; 4.2 and Task 6; 4.3 and Task 7; 4.4 and Task 8; 4.5 and Tasks 10, 11; 4.6 and Task 9; 4.8 and Tasks 1 to 4; 4.10 and FE-0 to FE-6; 4.9; 4.11 and Task 13; section 6 for the ordered PRs, tests, captures, guides and SOPs. Anchor questions in section 2; regulatory research with sources and confidence in section 3.
- **Type consistency:** `UserAccessService`, `TransactionGate`, `WalletService.available_balance`, `AdminAuditService.record`, `AdminApprovalService` names are used identically in every task that consumes them.
- **Proportion:** task bodies carry signatures, test names and decisions only; bodies are written by the builders.
