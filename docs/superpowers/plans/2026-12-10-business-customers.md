# Business Customers Framework (Implementation Plan)

> **STATUS: APPROVED 2026-12-10 10:24 WAT by Adebayo ("approve all"): B1 to B20 = the recommended defaults, plan as written.** His request (via the lead): "lets include it, so we can have the framework ready, and can be easily plug in". This reopens AML N21 for the **framework only**: everything is built and tested on staging behind flags that are off, with a fake Anchor client, and no live business is onboarded until a later go. Open items that do not block the build: Anchor's answers K1 to K10, AML Q17, his lawyer on the 5% owner rule (B5), and the dependencies in section 6 (AML Tasks 5b, 8, 10, 11; scan to pay #142).

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task by task. Steps use checkbox (`- [ ]`) syntax. Every task follows the same loop (write the failing test, see it fail, write the code, see it pass, commit); it is stated once here and not repeated per task.

**Goal:** A Timpbills user can open a business profile for a registered Nigerian business they own or direct, give its CAC details, directors, owners and documents, and have it checked by our compliance team and by Anchor's KYB. A verified business gets its own Anchor business account and a merchant QR that pays that account. Every piece is switched off by default, so it can be built and proven on staging and turned on later without new design.

**Architecture:** A `businesses` table linked to the owner's user, with officers (directors and owners) and documents beside it, and one state machine for verification. Identity checks on officers and sanctions and PEP screening go through hooks the AML plan already defines (`ScreeningProvider`, AML Task 10) plus a new `OfficerIdentityChecker`, each with a no-op and a fake. Anchor's business customer API (create `BusinessCustomer`, officers, documents, KYB trigger, `CURRENT` deposit account) sits behind an `AnchorBusinessClient` interface with a fake, the same pattern as every Anchor phase. A verified business's money lives in a **separate business account and ledger** (`business_accounts`), never in the owner's personal wallet. Scan to pay gets a new kind byte `M` (merchant) that resolves to the business and pays its account.

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Celery beat, `app/core/pii_crypto.py` (`encrypt_pii`, `blind_index`), pytest. Admin console: Next.js in `innocent98/timpbills-marketijng` (`/platform-admin`).

**Inputs this plan argues from:**
- AML plan `docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`: N21 (individuals only, "hooks: customer type, ₦10,000,000 corporate threshold"), the follow-up "business customers (KYB, directors and owners checks, corporate ₦10,000,000 threshold)" (section 7), the CTR row (3.1), screening hook (Task 10), risk rating and cases (Task 8), reporting (Task 11), access states and the Anchor freeze converge (4.1, Task 5b), Anchor question Q17.
- Scan to pay plan #138 (`docs/superpowers/plans/2026-12-10-scan-to-pay.md` on `docs/plan-scan-to-pay`) and build #142 (`feature/scan-to-pay`): AES-SIV codes, kind bytes `S` personal, `B` business (individual seller, behind `qr_business_enabled`), `R` request; "merchant (registered company) and NQR codes stay future kinds or versions"; F2 "registered companies (CAC, KYB, Anchor business accounts): future phase (AML N21)".
- Anchor's business customer docs, read 2026-12-10 (section 2).
- Existing identity storage: `users.bvn_ciphertext` and `bvn_bidx` via `encrypt_pii` and `blind_index` (`kyc_service._store_verified_id`).

## Global Constraints

- **No AI attribution anywhere in git or GitHub.** No branch name containing `claude`. Branch names are given per task.
- **Backend PRs go to `develop`; admin console PRs to the marketing repo `main`.** Builders open PRs and never merge; the lead merges on Adebayo's own "merge #N".
- **Local checks only:** `poetry run ruff check` on touched files, the touched test files, and the migration round trip on a scratch Postgres (remove the container after). Never the full suite, a shard, e2e, coverage or image scans on this Mac; CI runs them. A run not finished in a few minutes is killed. One heavy job at a time. Every sub-session brief repeats this rule.
- **Everything behind flags, all off by default** (section 4.8). With the master flag off, every business route answers 403 `FEATURE_DISABLED`, every webhook for a business customer is stored and ignored, and no Anchor business call is made.
- **No live Anchor business call** until Adebayo says so for that environment: `business_anchor_mode` is `fake` everywhere at first.
- **Officer BVN and NIN** are stored only as `encrypt_pii` ciphertext plus a `blind_index` and a last 4 for display. Never logged, never in Sentry, never returned in full, never shown to any admin role (masked only), exactly like a user's BVN.
- **Documents** are encrypted at rest, typed and size checked, and every download is audited (same rules as AML case attachments, N13).
- **A business event never touches a person's KYC.** Anchor sends `customer.identification.*` for individuals and businesses alike; routing is by the customer type and our own id map, and a test pins it.
- **Business money never mixes with personal money.** No path credits a business payment to the owner's personal wallet.
- **Tipping off is forbidden** (AML plan): customer text never mentions screening, AML, alert, case or investigation.
- **Copy for users:** no em dashes, en dashes or hyphens in any user-facing string.
- **Alembic:** chain from the develop head at build time (re-check), filename `YYYYMMDDNNNN_<desc>.py`, one head, upgrade, downgrade, upgrade on a scratch Postgres.
- **Docs per PR:** SOP in `docs/sop/`, FE guide `docs/fe-integration-guide-business.md` from **live staging captures only** against the fake (gaps labelled inline). The lead ticks `docs/checklist/master-build-checklist.md`; builders do not edit it.

## Review Focus

1. **A business KYB event marks a person verified** (or the reverse). Routing by `relationships.customer.type` and our `anchor_customer_id` map, never by a loose id match (Task B4).
2. **The owner is not who they say.** The owner must appear among the officers and their officer BVN must equal their own verified BVN (blind index compare), or the business cannot be submitted (Task B3).
3. **Business money in a personal wallet.** Merchant QR payments must credit only the business account ledger; a test fails if any business payment touches `wallets` (Task B8).
4. **Officer identity leaks.** No officer BVN, NIN or full ID number in any response, log, admin screen or audit `before` and `after` (Tasks B1, B5).
5. **A verified business that should be stopped keeps receiving.** Suspending the owner or the business freezes the business account through the converge pattern and makes its QR resolve inactive (Task B6).

---

## 1. Decisions (all approved at the defaults, 2026-12-10 10:24)

Plain words, one line each.

| # | The question in plain words | Recommended default |
|---|---|---|
| B1 | Who can open a business profile? | A Timpbills user at tier 2 or above (BVN and ID verified), in normal standing, on an Anchor wallet. |
| B2 | Which kinds of business at first? | Two: **registered business names** (BN: sole traders and partnerships) and **private limited companies** (RC). Trustees, cooperatives, government bodies, free zone and public companies are refused for now. |
| B3 | How many businesses per person? | One. |
| B4 | Must the person opening it be part of the business? | Yes. They must be listed as a director or an owner, and their BVN must match the one on their Timpbills account. |
| B5 | Who counts as an **owner** we must check? | Anyone holding 5% or more (Nigeria's "persons with significant control" rule; your lawyer to confirm). Plus every director. |
| B6 | What do we check on each director and owner? | Their BVN (name and date of birth must match), their NIN when given, and a sanctions and PEP screen (PEP means a politically exposed person). A PEP is not refused but needs a senior compliance approval and the business is rated high risk. |
| B7 | Who **reviews** a business? | Our compliance team first (are the details complete and do the names match), then Anchor's KYB. The business is verified only when both say yes. |
| B8 | Where does a business's **money** go? | Into its own Anchor business account, kept apart from the owner's personal balance. Never into the owner's personal wallet. |
| B9 | Can money **leave** a business account in this framework? | No. This framework only receives (by merchant QR). Paying out to the business's bank account or to the owner is a separate later plan, and the framework stays off in production until that exists. |
| B10 | Business **limits** | Settings with careful starting values: receive up to ₦10,000,000 a day and hold up to ₦20,000,000, to be replaced by Anchor's business limits once known. |
| B11 | Large movement report for businesses | Every single movement of ₦10,000,000 or more on a business account goes into the large transaction export (the corporate threshold the AML plan reserved). |
| B12 | Business **risk rating** | Every business starts at medium. Rules raise it to high for: a PEP director or owner, a high risk industry (betting, crypto, money transfer, jewellery and gold, real estate, used cars), a foreign director or owner, a business registered less than 6 months ago, or a screening match. Lowering a high rating needs a second person (as in the AML plan). |
| B13 | How often are businesses **checked again**? | High risk every year, others every 3 years, and whenever directors or owners change. |
| B14 | **Merchant QR** | A verified business gets its own QR showing its registered name and a "Verified business" mark. It pays the business account. The individual seller QR (business name on a personal account) stays as it is. |
| B15 | What name do payers see? | The registered name from CAC, exactly, with the owner's name not shown (unlike the seller QR, which always shows the person's BVN name). |
| B16 | Documents storage | Encrypted inside our database, 10 MB at most, PDF, PNG or JPG, then sent on to Anchor. |
| B17 | Who checks a director's BVN when that director is not a Timpbills user? | Anchor's KYB first (it collects each officer's BVN). We build our own check as a hook that does nothing until we buy a lookup (for example Dojah's BVN and CAC lookups), so it can be switched on later without new design. |
| B18 | Changes after verification (new director, new owner, new address) | Allowed, but the business goes back to review. It keeps receiving money while under review unless compliance pauses it. |
| B19 | App screens for business onboarding | Not in this plan. The backend endpoints are built and documented, and the app screens come when you decide to launch. The admin review screens are in this plan. |
| B20 | Fees for business accounts | None in this framework. Pricing comes with the payout plan. |

## 2. What Anchor's docs say (read 2026-12-10)

Pages read: [business-customer-creation](https://docs.getanchor.co/docs/business-customer-creation) (updated 2026-06-03), [business-customer-kyb](https://docs.getanchor.co/docs/business-customer-kyb) (2026-01-18), [manage-business-customers](https://docs.getanchor.co/docs/manage-business-customers) (2026-08-10), [overview-15](https://docs.getanchor.co/docs/overview-15) (compliance, 2026-12-04), [creating-deposit-account-resource](https://docs.getanchor.co/docs/creating-deposit-account-resource) (2026-02-23), [event-types-1](https://docs.getanchor.co/docs/event-types-1) (2026-07-24).

| Topic | What the docs say | Source |
|---|---|---|
| Create | `POST /api/v1/customers`, `data.type: BusinessCustomer`; attributes `address{country,state}`, `basicDetail{industry, registrationType, country, businessName, businessBvn, dateOfRegistration, description, website}`, `contact{email{general,support,dispute}, address{main, registered}, phoneNumber}`, `officers[]`. Answer: `verification.status: "unverified"`, `status: "ACTIVE"`, an `officerId` per officer. Required fields: not marked. | [creation](https://docs.getanchor.co/docs/business-customer-creation) |
| Registration types | `Private_Incorporated, Incorporated_Trustees, Business_Name, Free_Zone, Gov, Private_Incorporated_Gov, Cooperative_Society, Public_Incorporated`. The RC number is **not** a create field: it is sent as a document of type `RC_NUMBER` with `textData`. | [creation](https://docs.getanchor.co/docs/business-customer-creation), [kyb](https://docs.getanchor.co/docs/business-customer-kyb) |
| Officers | In the create body, or later `POST /api/v1/businesses/:id/officers`, `PATCH` and `DELETE .../officers/:officerId`. `role` `OWNER` or `DIRECTOR`; fields `fullName{firstName,lastName,middleName,maidenName}, nationality, address, dateOfBirth, email, phoneNumber, bvn, title, percentageOwned` (owners only); `identificationType` `DRIVERS_LICENSE, VOTERS_CARD, PASSPORT, NATIONAL_ID, NIN_SLIP` with `idDocumentNumber`. Officers may be from any country. Each officer shows `verification.status: "unverified"`; **whether Anchor checks an officer's BVN is not documented**. | [creation](https://docs.getanchor.co/docs/business-customer-creation), [manage](https://docs.getanchor.co/docs/manage-business-customers) |
| KYB | Trigger `POST /api/v1/customers/{customerId}/verification/business`. Required documents depend on registration type and date: `GET /documents?registrationType=&registrationDate=`; a customer's list `GET /api/v1/documents/{customerId}`. Example types for `Private_Incorporated`: `FORM_CAC_3, FORM_CAC_2, FORM_CAC_7, MEMORANDUM_OF_ASSOCIATION, RC_NUMBER, TIN, CERTIFICATE_OF_INCORPORATION, PROOF_OF_ADDRESS`. Upload `POST /api/v1/documents/upload-document/{customerId}/{documentId}` (multipart, `fileData` and `textData`). KYB levels, file limits, review times: **not documented**. The list for `Business_Name` is not shown. | [kyb](https://docs.getanchor.co/docs/business-customer-kyb), [creation](https://docs.getanchor.co/docs/business-customer-creation) |
| Events | `customer.identification.awaitingDocument` (carries `requiredDocuments[{type, description}]`), `.approved`, `.rejected`, `.error`, `.manualReview`, `.reenter_information`; `document.approved`, `document.rejected`; `customer.created`, `customer.updated`. **The same names as for individuals**: the customer relationship's `type` (`BusinessCustomer`) tells them apart. | [kyb](https://docs.getanchor.co/docs/business-customer-kyb), [event-types-1](https://docs.getanchor.co/docs/event-types-1) |
| Account | `POST /api/v1/accounts`, `productName: "CURRENT"`, customer type `BusinessCustomer`, only after KYB is complete; answer `type: CURRENT`, `currency: NGN`, `status: ACTIVE`. Business limits or tiers: **not documented**. | [creating-deposit-account-resource](https://docs.getanchor.co/docs/creating-deposit-account-resource) |
| AML | KYB verifies "the business and, where required, the directors or owners behind it"; screening "can include sanctions and politically exposed person checks". Ownership threshold: **not documented**. | [overview-15](https://docs.getanchor.co/docs/overview-15) |
| Sandbox | Examples use `api.sandbox.getanchor.co` with sample BVNs. Test outcomes or auto approval: **not documented**. | [creation](https://docs.getanchor.co/docs/business-customer-creation) |

**Doc inconsistencies to code defensively against:** industry values with a hyphen in examples and an underscore in the enum; `percentageOwned` in requests and `percentOwned` in answers; a director with `percentageOwned: 0` although it "applies only to OWNER"; the KYB trigger example on the live host; the trigger page lists only approved, error and rejected though `manualReview` and `awaitingDocument` exist; state casing `LAGOS` versus `Lagos`.

### 2.1 Questions for Anchor (Adebayo sends; the business part of AML Q17)

AML **Q17** asks which uses are allowed on our account; these are the business details. None blocks building the framework against the fake.

| # | Ask Anchor | Why |
|---|---|---|
| K1 | Are business customers allowed on our programme, for which registration types, and with what extra controls or approvals from you? | B2, launch |
| K2 | Which fields are required to create a `BusinessCustomer` and an officer? What is `businessBvn` (the proprietor's BVN for a business name?) | Task B2 |
| K3 | Do you verify each officer's BVN and NIN, and screen officers for sanctions and PEP? Can we read the results? | B6, B17 |
| K4 | What ownership share makes someone an `OWNER` you require (5%, 10%, 25%)? | B5 |
| K5 | Document lists for `Business_Name` and `Private_Incorporated` by registration date; file size, format and resolution limits; review times. | Task B3 |
| K6 | Is there a sandbox way to get each KYB outcome (approved, rejected, awaiting documents, manual review)? | Task B10 live captures |
| K7 | Limits and maximum balances for business `CURRENT` accounts, and fees. | B10, B20 |
| K8 | Can a book transfer go from an individual customer's account to a business customer's account in our organisation (the merchant QR payment)? Any limit? | Task B8 |
| K9 | Freeze, unfreeze and close for business accounts: same endpoints as individuals? | Task B6 |
| K10 | Does a large movement report or STR for a business go through you, as for individuals (AML Q2)? | B11 |

## 3. Scope

**In:** business profile linked to an owner; KYB data (CAC registration type and number, date, industry, addresses, contacts, TIN, expected monthly volume); officers with identity and screening hooks; documents; the verification state machine; Anchor business client and fake; webhook routing; compliance review API and admin console screens; AML additions (officer screening, business risk rating, ₦10,000,000 corporate threshold, business access states and freeze, monitoring facts); business account creation and its ledger (receive only); merchant QR kind `M` and paying a business; flags; staging proof against the fake.

**Out:** app onboarding screens (B19); money out of a business account and fees (B9, B20); trustees, cooperatives, government, free zone and public companies (B2); more than one business per person (B3); team members or staff logins for a business; invoices, settlement reports, POS; NQR.

## 4. Design

### 4.1 Verification states

```
draft ──submit──► submitted ──claim──► in_review ──┬─ request changes ─► changes_requested ──resubmit──► submitted
                                                   ├─ reject ─────────► rejected (final; a new profile may be started after 30 days)
                                                   └─ approve ────────► kyb_submitted ──► awaiting_documents ◄──┐
                                                                             │                 │ upload ──────┘
                                                                             ├─► kyb_manual_review
                                                                             ├─► kyb_rejected ─► in_review (compliance decides: fix or reject)
                                                                             └─► verified ──► (account opens) active
active ◄─► suspended (compliance, owner suspension) ; active ─► under_review (B18 change, keeps receiving) ; any ─► closed
```

- `submitted` needs: all required fields, at least one director, every owner of 5% or more (B5), the owner user among the officers with a matching BVN (Review Focus 2), every required document uploaded, every officer identity check not `failed`, every screening result either clear or reviewed.
- Anchor's `reenter_information` sends the business back to `changes_requested` with Anchor's reason mapped to our neutral reason list; `error` keeps the state and alerts ops.
- Every transition writes `business_verification_events` (from, to, actor user, admin or `anchor`, reason code, note) and, for admin actions, the chained admin audit row (AML Task 1).

Per officer: `identity_check` `not_run | pending | matched | mismatch | failed`; `screening` `not_run | clear | possible_match | confirmed_match | cleared_by_compliance`. Per document: `missing | uploaded | sent | approved | rejected`.

### 4.2 Data model (migration `YYYYMMDDNNNN_business_customers.py`)

- `businesses`: `id`, `owner_user_id fk users` (unique while not `closed`, B3), `legal_name`, `trading_name null`, `registration_type` enum (Anchor's eight values; B2 allows two), `registration_number` (RC or BN), `date_of_registration`, `industry` (Anchor enum, stored with our own spelling and mapped at the edge), `description`, `website null`, `email_general`, `email_support`, `email_dispute`, `phone`, `registered_address jsonb`, `operating_address jsonb`, `tin_ciphertext null`, `expected_monthly_volume` band enum (`under_1m, 1m_to_10m, 10m_to_50m, over_50m`, for monitoring), `status` (4.1), `risk_rating low|medium|high`, `risk_reasons jsonb`, `anchor_customer_id unique null`, `verified_at`, `next_review_at`, `merchant_epoch smallint default 0` (merchant QR reset), `created_at`, `updated_at`.
- `business_officers`: `id`, `business_id`, `user_id null` (set when the officer is a Timpbills user, always for the owner), `roles` (`director`, `owner`, or both), `first_name`, `middle_name`, `last_name`, `maiden_name null`, `date_of_birth`, `nationality`, `title`, `email`, `phone`, `address jsonb`, `bvn_ciphertext`, `bvn_bidx`, `bvn_last4`, `id_type` (Anchor's five), `id_number_ciphertext`, `id_number_last4`, `nin_ciphertext null`, `nin_bidx null`, `percentage_owned numeric(5,2) null`, `anchor_officer_id null`, `identity_check`, `screening`, `is_pep bool`, timestamps, `removed_at null`.
- `business_documents`: `id`, `business_id`, `officer_id null`, `doc_type` (Anchor's types), `anchor_document_id null`, `file_ciphertext bytea null` or `text_value null` (for `RC_NUMBER`, `TIN`), `mime`, `size_bytes`, `sha256`, `status`, `rejection_reason null`, `uploaded_by_user_id`, timestamps.
- `business_verification_events` (append only, update and delete refused by trigger).
- `business_risk_rating_events` (append only: from, to, reasons, actor, approval id).
- `business_accounts`: `id`, `business_id unique`, `anchor_deposit_account_id unique`, `account_number_masked`, `balance numeric(14,2) CHECK (balance >= 0)`, `status active|frozen|closed`, `compliance_frozen_at`, timestamps. Its own mirror; `wallets` is not touched.
- `business_ledger_entries` (append only): `id`, `business_account_id`, `direction in`, `amount`, `source` (`merchant_qr`), `payer_user_id`, `payer_transaction_id fk transactions`, `anchor_transfer_id`, `created_at`.
- Settings (all default off or conservative, section 4.8).

### 4.3 Owner and officer checks

- **Owner match (B4):** the owner's officer row gets `user_id = owner` and its BVN must equal the owner's verified BVN (`blind_index` compare with `users.bvn_bidx`); the owner's names and date of birth are copied from their verified record and are read only.
- **`OfficerIdentityChecker`** (new interface): `check(officer) -> IdentityCheckResult(matched: bool | None, reason)`. Implementations: `NoopIdentityChecker` (returns `not_run`; the default, B17), `FakeIdentityChecker` (scripted by BVN suffix on staging and in tests), and later a Dojah lookup adapter. When Anchor reports officer verification (K3), its result is stored too.
- **Screening:** each officer and the business's legal name go through AML Task 10's `ScreeningProvider.screen(name, dob, ids)` at submit, on every officer change and at each periodic review (B13). A `possible_match` blocks `submitted` until compliance clears or confirms it; a confirmed sanctions match means `rejected` plus an AML case; a PEP sets `is_pep` and needs `business.approve_pep` (B6).

### 4.4 Endpoints

User side, all under `/api/v1`, 403 `FEATURE_DISABLED` while `business_enabled` is off, and gated on B1.

| Method and path | Purpose |
|---|---|
| `POST /businesses` | create a `draft` |
| `GET /businesses/me` | the profile, officers (masked), documents, state, what is missing |
| `PATCH /businesses/{id}` | edit while `draft` or `changes_requested` (B18 after verification) |
| `POST /businesses/{id}/officers`, `PATCH` and `DELETE .../officers/{officer_id}` | officers; BVN and ID number write only |
| `GET /businesses/{id}/required-documents` | from Anchor's list (fake on staging) by registration type and date |
| `POST /businesses/{id}/documents` | multipart upload; `text_value` for `RC_NUMBER`, `TIN` |
| `POST /businesses/{id}/submit` | to compliance review |
| `GET /businesses/{id}/account` | the business account (masked number, balance) once `active` |
| `GET /transfers/scan/merchant-code`, `POST /transfers/scan/merchant-code/reset` | merchant QR (4.6) |

Admin side, new permissions `business.view` (support, compliance, super admin), `business.review` and `business.approve` (compliance, super admin), `business.approve_pep` (super admin, or compliance with a second approver), `business.suspend` (compliance, super admin). Every write audited with a reason.

| Method and path | Purpose |
|---|---|
| `GET /admin/businesses?status=&risk=&overdue=` | review queue with the SLA clock (N7 times) |
| `GET /admin/businesses/{id}` | profile, officers (masked ids, check and screening results), documents, Anchor state, events, risk history, account |
| `GET /admin/businesses/{id}/documents/{doc_id}` | download, audited |
| `POST /admin/businesses/{id}/claim`, `/request-changes`, `/approve`, `/reject` | review actions with reason codes |
| `POST /admin/businesses/{id}/officers/{officer_id}/screening` | clear or confirm a possible match |
| `POST /admin/businesses/{id}/risk-rating` | change rating (lowering high needs approval) |
| `POST /admin/businesses/{id}/suspend`, `/reactivate` | reactivation after an AML suspension needs a second approver (AML N8) |
| `POST /admin/businesses/{id}/rescreen` | run screening again |

Webhooks: `customer.identification.*`, `document.*`, `customer.updated` where `relationships.customer.data.type == "BusinessCustomer"` and the id is in `businesses.anchor_customer_id` go to `business_events.py`; everything else keeps today's individual path. Each event is confirmed by `GET /api/v1/customers/{id}` before a state changes.

### 4.5 Anchor business hook

`AnchorBusinessClient` protocol (`app/integrations/anchor/business.py`): `create_business_customer(BusinessInput) -> BusinessCustomer`; `add_officer`, `update_officer`, `remove_officer`; `list_required_documents(registration_type, registration_date)`; `list_customer_documents(customer_id)`; `upload_document(customer_id, document_id, *, file: bytes | None, text: str | None)`; `start_kyb(customer_id)`; `get_business_customer(customer_id)`; `create_current_account(customer_id) -> DepositAccount`; plus the existing `freeze_account` and `unfreeze_account`. `FakeAnchorBusinessClient` scripts every outcome (approved, awaiting documents, manual review, rejected, re-enter information, error) by a marker in the business description on staging. `business_anchor_mode` = `fake | sandbox | live` selects it; `fake` is the default everywhere.

### 4.6 Merchant QR (scan to pay)

Builds on #142 and plan #138 (kind bytes `S`, `B`, `R`; "merchant codes stay future kinds"):
- New kind byte **`M`**: plaintext `M | business id (16) | merchant_epoch (uint16)`, same AES-SIV key (`QR_SIGNING_KEY`) and version 1.
- `GET /transfers/scan/merchant-code` for the owner of an `active` business only; reset bumps `merchant_epoch` (5 a day, as personal and seller codes).
- Resolve: `kind: "merchant"`, `business_name` = the registered name, `verified_business: true`, `name` absent (B15), `recipient_ref` with a `biz` claim. It answers 400 `QR_CODE_INACTIVE` when `business_qr_enabled` is off, the business is not `active`, the account is frozen, the owner is suspended or closed, or the epoch is old. A request code (`R`) may be made for a business (`"merchant": true`) with the same single use rules.
- Pay: `POST /transfers/p2p` with that `recipient_ref` routes to a new `pay_business` branch: the payer side is unchanged (PIN token, idempotency, daily limit and shared total, spend lock, `available_balance`, transaction gate with counterparty `business:<uuid>`); the money moves by Anchor book transfer from the payer's deposit account to the business `CURRENT` account (K8); the payer's `p2p_sent` row carries `meta.source = "qr_merchant"`; on `COMPLETED` the business ledger gets an `in` entry and `business_accounts.balance` rises. The owner's personal wallet is never touched (Review Focus 3).
- Business limits (B10) are checked on the receiving side before the book transfer; above the limit the payer sees 422 `RECIPIENT_CANNOT_RECEIVE` with neutral text.

### 4.7 AML additions

| Addition | Design |
|---|---|
| Corporate threshold (B11) | AML Task 11's CTR export adds business accounts at ₦10,000,000 (individuals stay at ₦5,000,000); a test pins both boundaries. |
| Directors and owners screening | 4.3; results stored per officer; matches open an AML case (Task 8) with the business as subject. |
| Business risk rating (B12) | Rules computed at submit, on officer change and nightly; stored with reasons; manual change through `risk-rating` with approval when lowering; high risk shortens review (B13) and sets tighter rule thresholds. |
| Access states | A business follows `active`, `suspended`, `closed` plus the owner: owner `restricted` keeps the business receiving; owner `suspended` or `closed` suspends the business. A converge step like `anchor_freeze_service.converge` freezes the business account at Anchor on suspend and lifts only a freeze we placed. |
| Facts and monitoring | Each merchant payment writes `transaction_facts` for the payer (direction out, counterparty `business:<uuid>`) and a business side fact (direction in). Seeded alert only rules (thresholds as settings): inflow over the declared monthly band, many payers new to the platform in a day, owner paying their own business repeatedly (round tripping), inflow right after registration. |
| Periodic review (B13) | A beat job opens a review task when `next_review_at` passes; overdue reviews show red on the queue. |
| Tipping off | Rejections and changes requested use a neutral reason list ("A document could not be accepted", "Some details do not match our records"), never screening or AML words. |

### 4.8 Flags (all default off)

| Setting | Default | Effect |
|---|---|---|
| `business_enabled` | false | master switch for every user route and webhook handling |
| `business_anchor_mode` | `fake` | which Anchor client; `sandbox` and `live` need Adebayo's go per environment |
| `business_qr_enabled` | false | merchant codes and paying a business |
| `business_identity_checker` | `noop` | officer BVN and NIN check provider (B17) |
| `business_allowed_registration_types` | `Business_Name, Private_Incorporated` | B2 |
| `business_daily_receive_limit`, `business_balance_limit` | ₦10,000,000, ₦20,000,000 | B10 |
| `business_owner_threshold_percent` | 5 | B5 |

### 4.9 Admin console screens (marketing repo, `/platform-admin`, real endpoints only)

| Screen | Contents |
|---|---|
| Businesses queue | tabs by state (submitted, in review, changes requested, KYB pending, manual review, verified, suspended, rejected), risk badge, PEP badge, age and SLA colour, claim button |
| Business detail | header (legal name, type, RC or BN, state, risk, Anchor id); profile card; officers table (role, share, masked BVN last 4, identity check, screening with a "review match" drawer); documents list with viewer and status; Anchor KYB status and required documents; events timeline; risk history; business account card (masked number, balance, frozen flag) |
| Actions | claim, request changes (reason list plus note), approve (blocked while any match is open; PEP needs `business.approve_pep`), reject, change risk rating, rescreen, suspend and reactivate (approval inbox for reactivation) |
| Permissions | buttons hidden and routes refused without the permission; support sees the profile but not screening details |

## 5. File structure (new and changed)

| Kind | Files |
|---|---|
| Models | `app/db/models/business.py`, `business_officer.py`, `business_document.py`, `business_verification_event.py`, `business_risk_rating_event.py`, `business_account.py`, `business_ledger_entry.py`; `_enums.py` |
| Integration | `app/integrations/anchor/business.py` (protocol and real client), `fake.py` (business fake), `schemas.py` |
| Services | `business_service.py` (profile, officers, documents, submit), `business_review_service.py` (state machine, admin actions), `business_events.py` (webhooks), `business_risk_service.py`, `business_freeze_service.py` (converge), `business_account_service.py` (open account, ledger), `officer_identity.py` (checker interface, noop, fake); changed `scan_code.py` (kind `M`), `scan_to_pay_service.py` (merchant code and resolve), `anchor_money_service.py` (`pay_business`), `anchor_events.py` (routing), AML `screening.py`, `str_export.py` (corporate threshold) |
| API | `app/api/v1/endpoints/businesses.py`, admin routes, `transfers.py` (merchant code) |
| Workers | business KYB sweeper, periodic review job, nightly risk recompute |
| Tests | `tests/services/test_business_service.py`, `test_business_review_service.py`, `test_business_events.py`, `test_business_risk_service.py`, `test_business_freeze_service.py`, `test_pay_business.py`, `tests/services/test_scan_code.py` (kind `M`), `tests/api/test_businesses.py`, `tests/api/test_admin_businesses.py` |

## 6. Tasks (ordered, small PRs)

| Task | Branch | Size | Opus review |
|---|---|---|---|
| B0 Send questions K1 to K10 (Adebayo, not code) | none | n/a | n/a |
| B1 Models, migration, flags, officer id encryption | `feature/business-models` | M | **yes** (identity data) |
| B2 Anchor business client and fake | `feature/business-anchor-client` | M | no |
| B3 Profile, officers, documents, submit (user API) | `feature/business-onboarding-api` | L | **yes** (owner match, sensitive files) |
| B4 State machine, webhook routing, KYB sweeper | `feature/business-kyb-state` | M | **yes** (must not touch personal KYC) |
| B5 Admin review API and permissions | `feature/business-admin-review` | M | **yes** (permissions, PEP approval) |
| B6 AML additions: screening, risk rating, corporate threshold, freeze converge, facts | `feature/business-aml` | M | **yes** (AML, freeze) |
| B7 Business account opening and ledger | `feature/business-accounts` | M | **yes** (money ledger) |
| B8 Merchant QR kind `M` and paying a business | `feature/business-merchant-qr` | L | **yes** (money path, codes) |
| B9 Admin console screens | marketing repo `feature/admin-businesses` | L | no (routine review) |
| B10 Staging proof against the fake, captures, FE guide, SOP | `docs/business-guide` | M | no |

### Task B1: Models, migration, flags, officer id encryption (size M, Opus)

- [ ] Tables, enums, triggers and settings from 4.2 and 4.8.
- [ ] Tests (**Review Focus 4**): `test_officer_bvn_only_ciphertext_bidx_last4`, `test_officer_repr_and_audit_mask_ids`, `test_events_append_only` (Postgres), `test_one_open_business_per_owner`, `test_business_account_balance_non_negative`, migration round trip.

### Task B2: Anchor business client and fake (size M)

- [ ] Interfaces from 4.5; real client on the existing `_request`; hosts from settings.
- [ ] Tests: `test_create_maps_industry_spelling`, `test_percent_owned_both_spellings`, `test_rc_number_sent_as_text_document`, `test_upload_multipart_fields`, `test_fake_scripts_every_outcome`, `test_mode_fake_by_default`.

### Task B3: Profile, officers, documents, submit (size L, Opus)

- [ ] Tests (**Review Focus 2**): `test_flag_off_403`, `test_tier_and_state_gate_b1`, `test_registration_type_not_allowed`, `test_owner_must_be_officer_with_matching_bvn`, `test_owner_details_read_only`, `test_every_5_percent_owner_required`, `test_officer_bvn_write_only_never_returned`, `test_document_type_size_mime_checked_and_encrypted`, `test_submit_lists_missing_items`, `test_submit_blocked_by_open_screening_match`, `test_edit_only_in_draft_or_changes_requested`.

### Task B4: State machine, webhook routing, KYB sweeper (size M, Opus)

- [ ] Tests (**Review Focus 1**): `test_business_event_never_touches_user_kyc`, `test_individual_event_never_touches_business`, `test_event_confirmed_by_get`, `test_awaiting_documents_records_required_list`, `test_reenter_information_back_to_changes_requested`, `test_rejected_by_anchor_back_to_compliance`, `test_every_transition_writes_event`, `test_illegal_transition_refused`, `test_flag_off_webhook_stored_not_acted_on`.

### Task B5: Admin review API and permissions (size M, Opus)

- [ ] Tests: `test_every_business_admin_route_has_permission` (the AML route sweep), `test_approve_blocked_with_open_match`, `test_pep_approval_needs_pep_permission`, `test_document_download_audited`, `test_support_cannot_see_screening`, `test_rejection_text_has_no_aml_words`, `test_admin_never_sees_full_officer_ids`.

### Task B6: AML additions (size M, Opus)

- [ ] Tests (**Review Focus 5**): `test_officers_screened_on_submit_and_change`, `test_confirmed_sanctions_match_rejects_and_opens_case`, `test_risk_rules_raise_to_high`, `test_lowering_high_rating_needs_approval`, `test_ctr_business_boundary_at_10_000_000`, `test_owner_suspension_suspends_business_and_freezes_account`, `test_reactivation_lifts_only_our_freeze`, `test_periodic_review_opened_when_due`, `test_merchant_payment_writes_both_facts`.

### Task B7: Business account opening and ledger (size M, Opus)

- [ ] Tests: `test_account_opened_only_after_verified`, `test_open_account_idempotent_after_timeout`, `test_ledger_append_only_and_balance_matches_sum`, `test_nightly_ledger_reconcile_alerts_on_drift`, `test_no_money_out_path_exists` (B9: no route moves money out).

### Task B8: Merchant QR and paying a business (size L, Opus)

- [ ] Tests (**Review Focus 3**): `test_kind_m_seals_and_opens`, `test_unknown_kind_still_invalid`, `test_merchant_code_only_for_active_business_owner`, `test_resolve_shows_registered_name_and_verified_mark_only`, `test_resolve_inactive_when_flag_off_frozen_or_owner_suspended`, `test_reset_voids_old_merchant_code`, `test_pay_business_credits_business_ledger_not_wallet`, `test_pay_business_counts_payer_daily_limit_and_gate`, `test_pay_business_over_receive_limit_refused`, `test_owner_paying_own_business_flagged`, `test_merchant_request_code_single_use`.

### Task B9: Admin console screens (marketing repo, size L)

Screens from 4.9 on the real endpoints, vitest for the queue filters and the action guards.

### Task B10: Staging proof, captures, FE guide, SOP (size M)

With `business_enabled` and `business_qr_enabled` switched on **on staging only** and `business_anchor_mode = fake`: draft, officers, documents, owner mismatch, submit with missing items, compliance request changes, approve, each scripted Anchor outcome, account opening, merchant code, resolve, pay, suspend and freeze. Captures to `docs/fe-integration-captures/business/`, FE guide `docs/fe-integration-guide-business.md` with every Anchor dependent behaviour labelled "fake client, not verified against Anchor" until K6 is answered. SOP `docs/sop/2026-12-xx-business-customers.md`. Flags set back to off after the run.

### Build order and parallelism

```
B1 -> B2 -> B3 -> B4 -> B5
            B1 -> B6 (needs AML Tasks 8, 10, 11 and 5b merged)
      B4 -> B7 -> B8 (needs scan to pay #142 merged)
B5 on staging -> B9 ; B10 last
```

Two builders at most: A on B1 to B5, B on B6 to B8 once B1 and B4 are merged; the admin console builder starts B9 when B5 is on staging.

## 7. Test and capture plan

| Layer | What proves it |
|---|---|
| Unit and service | The test names in each task, all against the fake client and the noop and fake checkers. |
| Routing | `test_business_event_never_touches_user_kyc` and its mirror, with real Anchor payload shapes from the docs. |
| Money | `test_pay_business_credits_business_ledger_not_wallet` and the ledger reconcile on Postgres. |
| Migration | One head, upgrade, downgrade, upgrade on a scratch Postgres, container removed. |
| Staging | Task B10 journey with flags on for the run only, live captures, gaps labelled. |
| CI | Full suite, e2e and scans run in CI only. |

## 8. What is still unknown

Everything in 2.1. The answers that would change the design rather than settings: K1 (whether businesses are allowed at all), K3 (whether we must buy our own officer checks), K8 (whether a person to business book transfer works; without it the merchant QR needs another route), and AML Q17 above them. The legal points for Adebayo's lawyer: the 5% owner rule (B5), and the terms a business must accept before receiving payments.

## 9. Rollout and rollback

Staging only, flags off except during the B10 run. Turning it on anywhere real needs Adebayo's go, Anchor's answers to K1, K3 and K8, the payout plan (B9), and the AML tasks it depends on. Rollback: flags off (no route, no webhook action, no QR), revert the PRs; the migration downgrade only while no business exists.

## 10. Self-review

- **Brief coverage:** business type linked to an owner 4.2 and 4.3; KYB data (CAC type and number, directors and owners with BVN and NIN hooks, address, documents) 4.2 to 4.5; verification states 4.1; AML additions (₦10,000,000, officer screening, risk rating) 4.7; merchant QR kind byte 4.6; Anchor hook with fake and doc citations 2 and 4.5; questions for Anchor 2.1; admin screens 4.9; flags off 4.8; decisions 1; tasks with sizes and Opus flags 6.
- **Consistency:** `ScreeningProvider.screen`, `encrypt_pii`, `blind_index`, `converge`, `QR_SIGNING_KEY`, `meta.source`, `recipient_ref` match the AML plan, the scan to pay plan and develop.
- **Proportion:** task bodies carry interfaces, test names and decisions; code is the builders'.
