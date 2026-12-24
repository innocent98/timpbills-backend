# Timpbills Backend - Master Build Checklist

Single source of truth for what's built, in progress, and ahead. Kept as
GitHub task lists so progress is visible at a glance. Complements the SOPs
(`docs/sop/`, post-ship record of one change) and FE integration guides
(`docs/fe-integration-guide-*.md`).

> This checklist was created on 2026-09-12 alongside the admin edit-user
> feature. It currently maps the Admin console API surface (the area of active
> work); other modules will be back-filled as they are touched.

## 🟡 Stamp duty collection, ₦100 minimum, first live account (2026-12-17)

- [x] Stamp duty moved sender to Master before the transfer, returned on failure or return (backend #221; SOP `docs/sop/2026-12-17-stamp-duty-collection-and-min-transfer.md`)
- [x] Minimum transfer and money request ₦100 (backend #221, app #25 merged)
- [x] Anchor's refusal reason kept and logged (backend #222)
- [x] Released to production 2026-12-17 (release #223, merge 154de60b, deploy green, health 200)
- [ ] Anchor to enable the SAVINGS product on the live organisation (message sent 2026-12-17; blocks every account)
- [ ] Anchor to explain `customer.identification.approved` while the customer record says Tier 0 unverified
- [ ] Live proof: ₦10,000 bank transfer, check the sender's Anchor account lost the duty once only

## 🟡 Anchor live for staff, SportyBet fix, Cloudflare (2026-12-17, backend #216)
- [x] Released to production: Anchor on for staff only, webhook test accepted (`docs/sop/2026-12-17-anchor-staff-release.md`)
- [x] Cloudflare in front of the API; real visitor address read; mail records fixed
- [ ] Anchor live proof with real money (runbook Stage 2)
- [ ] SportyBet ID check in the app on production
- [ ] Mail aliases: support, hello, privacy, legal, dpo
- [ ] Close the direct route to the server (firewall to Cloudflare only)

## 🟡 SportyBet ID without the leading 0 (2026-12-17, branch `fix/sportybet-id-leading-zero`)
- [x] Add the 0 for SportyBet phone IDs; log why Sogo refuses a check
- [x] Released 2026-12-17 (#216)
- [ ] Check the same ID in the app

## Snapshot

- Modules mapped: 5 (Admin console API, Wallet funding, Session resilience, Phase 2 biometric backend, Passwordless biometric sign in) (original 2026-09-12 count, kept for history)
- Reconciled 2026-12-11: 38 module sections. ✅ done: 8. 🟨 merged or built, not finished or not in production: 23. 🟦 planned, not built: 0. No status marker (older sections): 7.
- Production backend: `efc5811` (released 2026-12-16; admin console released the same night). Where a section below says "production pending", the code is now in production; its feature switch decides whether users see it. Gift cards, betting and ePIN are on; Anchor, Showmax and JAMB are off; other switches were not changed.
- 2026-12-16 (lead 15 reconcile): pocket free lock and pocket gaps (#195, #199), business officers and KYB documents (#198, #200 to #202), business staging proof (#203) and the release switches (#204 to #207) are merged. No open PRs in any repo.
- 2026-12-14 (lead 13): AML Tasks 7 to 11, broadcast, send shortcuts, editable rewards and the admin console screens merged and on staging. Mobile design branch merged into timpbills `main` (#5, `444ead7`). Running: newest iOS fix, app polish, business B6 and B10.
- Added 2026-12-11: Scan to pay, Savings pockets, Cashback and Earn, Virtual cards, Business customers framework. AML and Post-Anchor products moved from 🟦 to 🟨.
- This file is NOT yet a complete map of the whole backend - it is seeded from
  the admin surface and grows as areas are worked. Treat unlisted modules as
  "not yet mapped here", not "not built".

## 🟨 Post-Anchor products on staging (approved 2026-12-09 with defaults N1 to N14; betting, ePIN, cashback C2 to C4, savings pockets P1 to P5 and virtual cards C1 to C8 merged to `develop` and on staging; production pending; mobile screens not built): betting funding, ePIN, cashback, savings pockets, virtual cards

Plan: `docs/superpowers/plans/2026-12-10-sogo-betting-epin.md` (betting, ePIN, cashback note; approved with defaults N1 to N14, 2026-12-09). Anchor study: `docs/specs/2026-12-10-anchor-cards-savings-feasibility.md`. Escrow plan: `docs/superpowers/plans/2026-12-10-escrow-scope.md` (delivered by the Weysure partner link in the in-app browser, no API, no native escrow; decided 2026-12-10). Bills (airtime, data, electricity, cable, education) stay on VTPass.

- [x] Sogo bills key: the existing `SOGO_SECRET_KEY` in staging already has bills read and write (N7, answered 2026-12-09); `SOGO_BILLS_SECRET_KEY` is an optional override
- [x] Sogo bills client (verify, fund, lookup by key), fake, settings (`feature/sogo-betting`, commit `1da7858`)
  - [ ] Real sandbox bills webhook body captured on staging (the webhook handler accepts `data` flat or nested under `data.transaction` until then)
- [x] PR2 encrypt delivered secrets at rest: ePIN packs, gift card codes, WAEC and JAMB PINs, backfill script (Task 3, Opus review) (done: `f634a4b9`, gift card encryption at rest #95; box was stale)
- [x] Betting funding backend built on `feature/sogo-betting` (2026-12-09): verify, fund, recent, config, providers, webhook routing, 2-minute sweep, admin requery, N3 limits, N5 18 plus, N4 shared daily total, shared-account AML flag, `betting_funded` push. SOP `docs/sop/2026-12-09-betting-funding-sogo.md`
  - [x] Opus adversarial review done (no critical or high; DOB lock after KYC and verify account-age fixed, rest in SOP follow-ups)
  - [x] PR #100 to `develop`, CI green, merged
  - [x] Staging: flag `BILL_BETTING_ENABLED` on (#121), live captures against the Sogo sandbox (2026-12-09, one ₦100 order, `docs/captures/betting-staging/`), FE guide Part 1 updated
  - [ ] Real Sogo bills webhook body (staging logs) and the refunded/stuck sandbox outcomes
- [x] PR4 ePIN (recharge card packs) built on `feature/sogo-epin` (2026-12-09, on #100 and the encryption PR #95): catalogue (airtime tab from Sogo stock, exam tab WAEC from VTPass), buy, sealed packs (AES-GCM, `epin_packs`), owner-only image endpoint, pack fetch and 24 h ops give-up, 2-minute sweep, N9 limits, `epin_ready` push. SOP `docs/sop/2026-12-09-epin-recharge-cards-sogo.md`, FE guide Part 2, captures `docs/captures/epin/`
  - [x] Task 5b: NECO and NABTEB are not in the VTPass catalogue (sandbox and production, 2026-12-09), so the exam tab is WAEC only
  - [x] Opus adversarial review of the secret storage done (no critical or high; pack identity, SVG allow-list, exam 422, index range fixed)
  - [x] PR #103 to `develop`, CI green, merged 2026-12-10 (`1bdce6e`)
  - [x] Staging: `BILL_EPIN_ENABLED` on, item encryption keys already set (PR #133, merged 2026-12-10, `e6c5229`); catalogue route live (401 without sign in)
  - [ ] Staging captures against the Sogo sandbox, first live purchase to confirm real card images and retention
- [ ] PR5 staging captures, FE guide `docs/fe-integration-guide-sogo-betting-epin.md`, SOP (Task 6)
- [ ] Mobile M1 betting, M2 ePIN, M3 history and pay again (after backend on staging) (2026-12-14: betting and ePIN screens are on mobile `main` against the real API; not verified on a device; history and pay again not confirmed)
- [x] C1 store VTPass commission rate per bill (2026-12-09, `feature/commission-capture`, SOP `docs/sop/2026-12-09-vtpass-commission-capture.md`; no money moves, collects data)
- [ ] Cashback and Earn tab, remaining: C2 rules and accrual, C3 move to balance and void on refund, C4 referral milestones, weekly tasks, `GET /earn`, C5 app Earn tab at handoff parity
  - Update 2026-12-11: C2 to C4 merged to `develop` 2026-12-10 (#140, #144, #147), see "Cashback and Earn" below; C5 app Earn tab still open
- [ ] Savings pockets as our own ledger on staging (option A in the feasibility note), needs its own plan
  - Update 2026-12-11: plan merged (#139); backend P1 to P5 merged to `develop` 2026-12-10, see "Savings pockets" below; P6 mobile and P7 staging proof still open
- [x] Escrow: decided 2026-12-10, Weysure partner link only (no API, no native escrow, no Timpbills money)
  - [ ] W-0 Adebayo asks Weysure: live date, return URL, commission terms, web view check
  - [ ] W-1 Escrow intro screen opening the Weysure link (mobile only, no fee number, "Weysure holds the money")
  - [ ] W-2 "Back to Timpbills" return URL (optional)
  - [ ] W-3 Record partner commission terms
  - [ ] W-4 SOP and checklist entry; production release waits for Weysure to confirm it is live
- [ ] Virtual cards: Anchor answers (naira or USD, sandbox, fees, disputes) first; our side can be built against a fake client
  - Update 2026-12-11: plan merged (#137); backend C1 to C8 merged to `develop` 2026-12-10/11 against the fake client, see "Virtual cards" below; Anchor answers still open
- [x] Production Dojah step-up widget (live app) in the encrypted production env; betting kept off in production (PR #136, merged 2026-12-10)
- [ ] Live later, on Adebayo's word only: Sogo Agent Tier and live keys, live webhook, Anchor card programme

## 🟨 AML controls and admin back-office (plan approved 2026-12-09; Tasks 0 to 11 and the admin screens merged and on staging 2026-12-14; engine mode still off; production pending Adebayo's release word; Tasks 12 to 14 open)

Why: Anchor requires AML controls and a real admin back-office before approving live access. Audit: `docs/research/2026-12-10-aml-admin-audit.md`. Plan and decisions N1 to N21: `docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`. Controls page for Anchor (skeleton, nothing claimed yet): `docs/compliance/aml-controls-summary.md`. Everything is built and proven on staging.

- [x] Audit of what exists (2026-12-09, read-only)
- [x] Design and implementation plan written
- [x] Adebayo approval of the plan and N1 to N21 ("approve with defaults", 2026-12-09 17:38 WAT, confirmed again 18:00 WAT)
- [ ] Anchor answers Q1 to Q11 and the AML requirement list pasted into the plan
- [x] Task 0 manual refund guards (PR #93 `fix/admin-refund-guards`, merged 2026-12-09)
- [x] Task 1 admin audit log, hash chained, append only (`feature/aml-admin-audit-log`, PR #104, merged 2026-12-09)
- [x] Task 2 admin roles and permissions, default deny (`feature/aml-admin-roles`, PR #105, merged 2026-12-09)
- [x] Task 3 two-factor login and session rules (`feature/aml-admin-2fa`, PR #106, merged 2026-12-09)
- [x] Task 4 settings write path and two-person approvals (`feature/aml-approvals-settings`, PR #111, merged 2026-12-09); maker-checker with break-glass, settings registry, limits and refund threshold from settings, expiry sweep, FE guide section 9 with 42 live captures, Opus reviewed (SOP `2026-12-10-aml-approvals-settings.md`)
- [x] Task 5a user access states: restrict, suspend, reactivate, close (PR #122 `feature/aml-user-access-state`, merged 2026-12-09 via #128, migration 202612200001)
- [x] Task 5b Anchor freeze and unfreeze, frozen-state reconcile (PR #128 `feature/aml-anchor-freeze`, merged 2026-12-09, migration 202612200002; verified live on the Anchor sandbox)
  - [ ] Capture a real Anchor account.frozen/unfrozen/closed webhook payload and tighten the id lookup (handler logs its keys)
  - [ ] "Do not freeze" waiver for special cases (plan mentions it; not built)
  - [ ] Faster retry of a failed Anchor freeze than the daily 03:17 reconcile
  - [ ] Endpoint-level freeze tests (eager Celery cannot run inside the async test loop)
- [x] Central customer contact masking by permission, all admin routes (PR #125 `fix/admin-contact-masking-central`, merged 2026-12-10, `6dea3e3`)
- [x] Fix: one pending privileged admin create per email, 409 `APPROVAL_ALREADY_PENDING` (PR #131 `fix/admin-create-approval-dedupe`, found live on staging, merged 2026-12-10, `845eb2b`; not yet re-run on staging)
- [x] Task 6a transaction facts + user devices + admin search/CSV export (`feature/aml-transaction-facts`, PR #135, merged 2026-12-10, `10fe70b`; SOP `docs/sop/2026-12-10-aml-transaction-facts.md`; FE guide admin-security §13)
  - [x] transaction_facts side table written with every tx (same DB transaction); user_devices from X-Device-Id
  - [x] extended GET /admin/transactions filters (amount, direction, counterparty, device, ip, references) + audited CSV export (tx.export, 10k cap)
  - [x] daily missing-facts check (Celery beat 04:23) + backfill script (dry run default)
  - [x] migration 202612200003
  - [x] backfill run on staging 2026-12-10 (100 written, 0 failed, rerun 0; merge 10fe70b)
  - [ ] backfill run on production (Adebayo's word, after release)
  - [ ] mobile X-Device-Id header (Task 12, redesign successor)
  - [x] Fix: X-Device-Id accepts "_" (app ids are URL safe; about 40% of installs had a null device): PR #152 `fix/device-id-underscore`, merged 2026-12-10. No migration
- [x] Task 6b transaction gate + payment holds + wallet holds + flags/notes/timeline (`feature/aml-transaction-holds`, PR #145, merged 2026-12-10, `0c0a6db`; SOP `docs/sop/2026-12-10-aml-transaction-holds.md`; FE guide admin-security §14)
  - [x] TransactionGate before every money write (P2P, bank, all purchases); stored facts fail closed, rules fail open
  - [x] payment reviews into the holds queue, release (single use 24 h) / block (24 h); 423 TRANSFER_UNDER_REVIEW with the same reference on resend
  - [x] wallet holds (available_balance on every rail, race-safe placement, silent holds hidden from the customer)
  - [x] transaction flags + `flagged` filter, append-only notes, user timeline
  - [x] step-up grants + policy hook for N18; migration 202612200004
  - Follow-ups: see "Deferred follow-ups" (AML 6b)
- [x] N18 customer step-up (`feature/customer-step-up`, PR #163, stacked on #145, merged 2026-12-10, `ccfd37e`)
  - [x] N18 settings + 12 h cool-off on weakening (notice protection_weakening_scheduled)
  - [x] Step-up start/complete with the Dojah judge (liveness + BVN photo match); fails closed; no score gives 503 and no lockout count
  - [x] 423 lockout after failed step-ups
  - [x] X-Step-Up-Token honoured on every money rail (middleware + context var)
  - [x] SOP `docs/sop/2026-12-10-customer-step-up.md` + FE guide `docs/fe-integration-guide-customer-step-up.md` (53 local captures; real Dojah widget round trip NOT run)
  - [x] Production widget id in the encrypted production env (PR #136, see "Post-Anchor products")
  - [ ] Staging: confirm the Dojah step-up widget returns a face match score (KYC widget returned null)
  - Note: security_events created here; AML Task 7 must reuse it. The 6b 428 key changed from step_up_token to step_up_id, TTL 15 to 10 min.
- [x] Task 7 monitoring engine, rules, alerts (`feature/aml-monitoring-engine`), 7 day shadow run on staging (merged 2026-12-14, #183; engine mode is off on staging, so the 7 day shadow run has not started)
  - [x] Engine (off, shadow, live), 14 rules, alerts queue API, R04 and R07 pause payments, tests, migration `202612250007`, Opus review fixed (built 2026-12-14; PR open, not merged)
  - [x] SOP `docs/sop/2026-12-14-aml-monitoring-engine.md` + FE guide `docs/fe-integration-guide-admin-aml.md` (29 local captures; `live` mode not exercised against an environment)
  - [ ] Merge, deploy to staging, 7 day shadow run, review thresholds, then `live`
- [x] Task 8 cases, notes, attachments, decisions, risk rating (`feature/aml-cases`) (merged 2026-12-14, #177; staging captures open)
- [x] Task 9 erroneous transfer recall workflow (`feature/aml-transfer-recall`) (merged 2026-12-14, #187; forced reversal ships off; contact, hold and decisions not tried on staging)
- [x] Task 10 screening hook and internal watch list (`feature/aml-screening-hook`) (merged 2026-12-14, #176; screening switch off)
- [x] Task 11 STR and CTR exports, management report, retention policy (`feature/aml-reporting`) (merged 2026-12-14, #178; staging captures open)
- [ ] Task 12 mobile: device id header and calm screens for the new error codes
- [x] FE-0 admin console foundation (marketing repo: lockfile, tests, CI, shared components, 2FA login) (marketing `develop`)
- [x] FE-1 audit log, admins and roles, approvals inbox (marketing `develop`)
- [x] FE-2 users and user detail with timeline and controls (marketing `develop`)
  - Note (2026-12-11): FE-0 to FE-2 build session started 2026-12-10. They first shipped on marketing `main`, which auto-deploys production on Vercel, and crashed the production admin login (they need the AML admin API, which is not in production). Production console reverted 2026-12-11 (marketing PR #8). The new console now lives on marketing `develop` (staging.timpbills.com); re-ship to production with the backend production release. Left unticked until verified on staging.
  - [x] Staging CORS allows `staging.timpbills.com` for the admin console (PR #172 `chore/staging-admin-cors`, merged 2026-12-11, `6a1dbd3`)
- [x] FE-3 transactions filters, flags, notes, holds (marketing #13, 2026-12-14)
- [x] FE-4 alerts and cases (marketing #14, #16, #17)
- [x] FE-5 transfer reports, refunds with approvals, Anchor ops (9 endpoints with no screen today) (marketing #20, #21, #23; recall actions not tried on staging)
- [ ] FE-6 settings, limits, rules (2026-12-14: Settings #11 and AML rules #14 merged; a separate limits screen not confirmed)
- [ ] Task 14 privacy notice and consent wording (Adebayo and lawyer own the text)
- [ ] Task 13 staging captures, FE guides (`fe-integration-guide-admin-*.md`), SOPs, controls summary completed with real evidence (2026-12-14: partly done; admin AML guide section 3 lists wrong break glass fields)
  - [x] Admin security (audit log, roles, 2FA, sessions) confirmed on staging 2026-12-09 with four staging test admins: `docs/fe-integration-captures/aml-admin-staging/`, guide section 12; admin creation with approvals re-captured after #111 (`approvals/`, section 12.1). PR #123 merged 2026-12-10 (`52804a5`)

## 🟨 Scan to pay, Timpbills QR (merged to `develop` 2026-12-10, #142 `785781e`; on staging; production pending)

Plan: `docs/superpowers/plans/2026-12-10-scan-to-pay.md` (PR #138, merged 2026-12-10). SOP: `docs/sop/2026-12-10-scan-to-pay.md`. FE guide: `docs/fe-integration-guide-scan-to-pay.md`. v1 is our own QR only; NQR interop is a later phase.

- [x] Plan PR #138 merged 2026-12-10 (`07f72ae`)
- [x] `QR_SIGNING_KEY` env (PR #143 `chore/env-qr-signing-key`, merged 2026-12-10)
- [x] Backend on `feature/scan-to-pay`, PR #142 merged 2026-12-10: personal code and reset, business name and code (`qr_business_enabled`, tier 2+), request QR (₦50 to ₦5m, 15 minutes, paid once), resolve with a payer-bound `recipient_ref`, admin clears a business name; paying uses the existing `POST /transfers/p2p` (no new money path); migration `202612200101`
- [x] Local captures (52) + FE guide + SOP
- [x] Staging captures (23, real Anchor sandbox, three ₦100 sends): `docs/fe-integration-captures/scan-to-pay-staging/` (PR #164, merged 2026-12-10)
- [ ] Production: `QR_SIGNING_KEY` in the production env, then the release (Adebayo's word)
- Follow-ups: see "Deferred follow-ups" (scan to pay); mobile and marketing `/pay/<code>` in "Backlog / upcoming"

## 🟨 Savings pockets P1 to P5 (merged to `develop` 2026-12-10: #148, #151, #154, #157, #158; on staging behind `POCKETS_ENABLED`; production pending)

Plan: `docs/superpowers/plans/2026-12-10-savings-pockets.md` (PR #139, merged 2026-12-10; P1 to P15 approved at defaults, P1 no interest). SOP: `docs/sop/2026-12-10-savings-pockets.md`. FE guide: `docs/fe-integration-guide-pockets.md`. Own ledger (option A), no Anchor sub-accounts.

- [x] P1 models, migration, settings, flag (#148, `83e5bbf`)
- [x] P2 pocket service, locks, `available_balance`, shortfall rule (#151, `bc01eaf`)
- [x] P3 seven `/pockets` routes and wallet fields, 46 local captures (#154, `09fdefc`)
- [x] P4 history, statement, spend, reports, deletion, facts (#157, `bc1694e`)
- [x] P5 admin read and nightly check (#158, `279520d`)
- [x] Flaky pocket ledger test fixed (PR #166 `fix/pocket-ledger-test-flaky`, merged 2026-12-10)
- [x] Free lock (target date, opt in lock until a date, 48 hour break, no fee): merged to `develop` 2026-12-15 (#195, staging captures #197), production pending; SOP `docs/sop/2026-12-15-pocket-free-lock.md`; FE guide section "Free lock and target date"
  - [x] Migration `202612300001`, `pocket_lock.py` rules, service checks under the row locks, 3 routes, admin read fields, break push
  - [x] 82 tests incl. 7 on real Postgres; Opus review no blocker
  - [x] App screens: `innocent98/timpbills#17` (`feature/pocket-free-lock-app`), merged 2026-12-15, simulator pass on staging 2026-12-15
  - [x] Staging captures: 34, `docs/fe-integration-captures/pockets-lock-staging/` (2026-12-15)
- [x] Pocket gaps closed 2026-12-15 (backend #199, app innocent98/timpbills#18, both merged 2026-12-15; SOP `docs/sop/2026-12-15-pocket-gaps.md`)
  - [x] Ready push: 15 minute sweep, once per lock (break finished, lock day); migration `202612310001`
  - [x] Shortfall takes unlocked pockets first, a locked pocket only as a last resort, says so on the row, History label and push
  - [x] Break, cancel, break loop: one break request per pocket per 24 hours (`POCKET_BREAK_COOLDOWN`, `lock.break_available_at`)
  - [x] Account deletion names the locked pocket (`POCKET_LOCKED_NOT_EMPTY`)
  - [x] 37 new tests (7 on real Postgres), 23 local captures; Opus review no blocker
  - [x] App: edit or clear the target date from the pocket screen, deletion screen line (app PR innocent98/timpbills#18, merged 2026-12-15)
  - [ ] Staging captures of the gaps after the backend is deployed
- [x] P6 mobile screens (timpbills#9, merged 2026-12-14; free lock and gaps screens #17, #18)
- [ ] Ready push (`pocket_lock_ready`) seen on staging: needs a finished 48 hour break
- [ ] P7 staging proof, captures, FE guide refresh, SOP
- [ ] Production: release, then `POCKETS_ENABLED` on (Adebayo's word)

## 🟨 Cashback and Earn C2 to C4 (merged to `develop` 2026-12-10: #140, #144, #147; on staging; production pending)

Plan: `docs/superpowers/plans/2026-12-10-sogo-betting-epin.md` section 8 (defaults N11, N14). SOPs: `docs/sop/2026-12-10-earn-cashback-engine.md`, `docs/sop/2026-12-10-earn-move-and-clawback.md`, `docs/sop/2026-12-10-earn-tasks-referrals-view.md`. FE guide: `docs/fe-integration-guide-earn.md`. C1 (commission capture) is in "Post-Anchor products".

- [x] C2 cashback engine and Earn ledger (#140, `f60a189`), behind `CASHBACK_ENABLED`
- [x] C3 move to balance, void on refund, clawback, hourly sweep, alarms (#144, `90278d5`)
  - [x] Clawback is a checked debit (never held, pocket or in-flight money; short waits, hourly sweep; Anchor stops after 3 refusals with ops_alert earn_clawback_stuck); Opus no blocker (heads #144 4f21ed9f, #147 d7cbd0f6)
- [x] C4 `GET /earn`, weekly tasks, referral milestones, transfer rule (#147, `bfb2932`)
- [x] Re-chain (lead 12, 2026-12-10 19:55): C2 #140 (03cb9dd) re-chained 202612210001 to 202612220001 (pockets); C3 #144 (219f62d), C4 #147 (803c354); pg wallet-lock race test added; merged in order
- [ ] C5 app Earn tab at handoff parity (mobile) (2026-12-14: tab reads live `/earn`; Move to balance and task claim not checked live)
- Follow-ups: see "Deferred follow-ups" (cashback)

## 🟨 Virtual cards C1 to C8 (merged to `develop` 2026-12-10/11: #149, #150, #156, #167 to #171; on staging, fake Anchor card client; production pending)

Plan: `docs/superpowers/plans/2026-12-10-virtual-cards.md` (PR #137, merged 2026-12-10). SOPs: `docs/sop/2026-12-10-cards-*.md` (8 files). FE guide: `docs/fe-integration-guide-cards.md`. Anchor answers (A2, A8, A11 and the card programme) still open.

- [x] C1 Anchor card client + fake (#149, merged 2026-12-10, `7ae68d7`, no migration)
- [x] C2 models: 4 tables, 3 tx types, 5 settings, migration 202612230001 (#150, merged 2026-12-10, `259d772`)
- [x] C3 create a card with the ₦1,000 fee, refund once, webhook + sweeper, 22 live captures, FE guide (#156, merged 2026-12-10, `bf17a1e`; Opus review done, all findings fixed 28240fc incl. a High sweeper race)
- [x] C4 fund + unfund (card_transfers outbox, mirror debit on completed, sweeper, cardTransfer webhooks) (#167, merged 2026-12-10, `fa0a9f2`; Opus 2H/2M/1L fixed 1e4aabd1)
  - [x] GET /cards (+ detail) open to existing card holders with the flag off, so unfund is reachable (lead decision 2026-12-10 17:50; done in C4 head 1d93ca62; the earlier unticked pending line is superseded by this newer one)
- [x] C5 card payments, summary, reconcile (#168, merged 2026-12-10, `9e09138`; squashed to clear GitGuardian 43020909, Adebayo: "Squash and force push")
- [x] C6 card freeze, compliance converge, close (#169, merged 2026-12-11, `c7c8835`; migration 202612230002; Opus 1H/2M/2L fixed)
  - [ ] Known gap A11 (cancel with balance; frozen card transfer out) is fake-only, needs Anchor's answer
- [x] C7 reveal token (#170, merged 2026-12-11, `d59c945`; Opus 3 lows fixed, captures 70 to 74)
  - [ ] Anchor card details call not verified (A2, A8)
- [x] C8 reports + admin card routes (#171, merged 2026-12-11, `9cea024`; Opus 1M/2L fixed + tipping-off fix, meta.origin stripped; captures 75 to 94; reports.resolve = support, compliance, super admin)
- [x] C9 mobile screens (timpbills) (cards UI on mobile `main`; staging run passed 2026-12-11 to 13; in app PIN sheets not seen live)
- [ ] Staging fake cards shared + fake details route (`fix/staging-fake-cards-shared`, 2026-12-11; SOP `docs/sop/2026-12-11-staging-fake-cards-shared.md`, captures 95 to 98): fake card state in Redis for every worker, rebuilt from the `cards` row when missing; `GET /cards/fake-details` (dev, test, staging only)
  - [x] Built + tests (fakeredis, real Redis smoke)
  - [ ] PR merged to `develop`, `API_PUBLIC_BASE_URL=https://staging-api.timpbills.com` in the staging env, staging re-check of fund + Show details
- [ ] C10 SOP, FE guide shell, flag on staging
- [ ] C11 sandbox proof and live captures (after A2)
- Follow-ups: see "Deferred follow-ups" (cards)

## 🟨 Business customers framework (B1 to B10 merged to `develop` as far as the Anchor sandbox allows; behind flags; production pending)

Plan: `docs/superpowers/plans/2026-12-10-business-customers.md` (PR #146, merged 2026-12-10). SOP: `docs/sop/2026-12-10-business-customers.md`. FE guide: `docs/fe-integration-guide-business.md`. Everything behind flags.

- [x] B1 models, migration, flags, officer id encryption (#153, merged 2026-12-11, `95504de`): seven tables (three append only), officer ids as ciphertext + blind index + last 4, receive only ledger, switches off with env stops; migration 202612250001
- [x] B2 Anchor business client and fake (#155, stacked on #153, merged 2026-12-11, `b51a407`): interface + real client, tolerant parsers, mode/host guard, fake scripting every KYB outcome. Shapes from Anchor docs only (K6 open, not verified live)
- [x] B3 business onboarding API (profile, officers, documents, submit) (#159, merged 2026-12-11, `0009b96`), FE guide + SOP; migration 202612250002
- [x] B4 KYB with Anchor, webhook routing by customer type, KYB sweeper (#161, stacked on #159, merged 2026-12-11, `f7e130e`): send claim, no double create, GET-confirmed status, awaiting documents upload path, 15 min sweep; migration 202612250003
- [x] B5 admin review API + permissions (claim, request changes, reject, approve via Celery, audited downloads, masked officer ids) (#165, stacked on #161, head 7890b9cf, Opus fixed, merged 2026-12-11, `34cb26b`); migration 202612250004
- [x] B6 AML additions (#190, merged 2026-12-14)
- [x] B7 business account opening and ledger (started 2026-12-11) (merged, #174)
- [x] B8 merchant QR and paying a business (started 2026-12-11) (merged, #175)
- [x] B9 admin console screens (business review, marketing #22, 2026-12-14; detail and actions not exercised on staging: no business account there)
- [x] B10 staging proof against the Anchor sandbox, captures, FE guide, SOP (#203, merged 2026-12-15), with the fixes it found (#198, #200, #202) and officer details required at submit (#201)
- [ ] Everything after business verification (account, balance, merchant code, pay a business, suspend and freeze): NOT proven, the sandbox left KYB `pending`
- [ ] App business sign up screens: ON HOLD (Adebayo 2026-12-15)

## 🟨 Anchor BaaS phase 7, Paystack migration and production cut-over (rollout gate #80 and migration #81 merged; production cut-over Tasks 14 to 17 not started), production unchanged

Plan: `docs/superpowers/plans/2026-12-10-anchor-phase7-cutover.md` (approved 2026-12-08 22:39 WAT, N1 to N12 defaults, L1 to L22, R1 to R3). SOP: `docs/sop/2026-12-10-anchor-phase7-cutover.md`. Runbook (draft): `docs/deployment/anchor-cutover-runbook.md`. Ledger: `timp/docs/ledgers/2026-12-10-anchor-phase7-cutover/`. Task 0 facts: `timp/docs/research/anchor-phase7/README.md`.

- [x] Task 0 facts (read-only census, totals only)
- [x] Task 1 per-user rollout gate `anchor_enabled_for` (`off`/`staff`/`public`, fails closed to `staff`), staff allow-list (PR A, Opus reviewed)
- [x] Task 2 minimum app version: 426 `APP_UPDATE_REQUIRED` on money routes (PR A)
- [x] Task 3 L5 activation for existing verified users `POST /account/bank/activate`, attempt cap, throttle (PR A)
- [x] Task 4 schema: `anchor_wallet_migrations`, `anchor_notice_sends`, enums (migrations `202612100001`, `202612100002`)
- [x] Task 5 `WalletMigrationService`, auto-migrate, batch script; exact-balance check and 12-attempt `needs_ops` cap (lead ruling) (Opus reviewed)
- [x] Task 6 late DVA credits forwarded through Master (Opus reviewed + fixes)
- [x] Task 7 public switch: frozen Paystack wallets, card top-up 410, `BALANCE_MOVING`, provider re-check under lock
- [x] Task 8 notices script, DVA deactivation script, admin migrations list, daily summary
- [x] Task 9 Postgres concurrency tests `tests/pg/` (CI Postgres)
- [x] PR B whole-diff Opus review; should-fixes folded into `99a3570`
- [x] Task 10 SOP, checklist, runbook draft
- [x] Task 11 mobile R1 on timpbills `main` (`64b295b`): version header, update screen, activation, migration banner, 1.2.8+11
- [x] PR #80 and #81 CI green, merged on Adebayo's word (staging `anchor_rollout = public` row first, L3); staging image `dbd9a5a`
- [x] Task 12 old-build behaviour check (2026-12-09): with min build 0 a header-less call passes [P7-07]/[P7-08]; follow-up run (approved in session, restored): 426 verified live [P7-70] to [P7-78]; old iOS build 1.2.7+10 shows the 426 as "confirming your payment" (finding h); Android NOT verified. Staff mode verified at API level [P7-80] to [P7-93] (finding i)
- [x] Task 13 staging journey (2026-12-09): captures `docs/fe-integration-captures/anchor-phase7-staging/`, FE guide `docs/fe-integration-guide-anchor-migration.md`, sim pass `sim-pass-2026-12-09.md` (steps 2 to 4 PASS, 5 partial, 1 and 6 not run). L5 activation, auto-migration (₦1,000 in 2 s) and a bill from the moved balance verified live; BALANCE_MOVING, 426, staff mode, DVA forward, notices and DVA deactivation applies NOT verified live
- [ ] Finding (h): warn old store builds before the minimum is raised (plan `timp/docs/ledgers/2026-12-10-anchor-phase7-cutover/finding-h-plan.md`, SOP `docs/sop/2026-12-09-app-build-last-seen-adoption.md`)
  - [x] 1. Last seen build recorded by the auth gate (`users.last_seen_app_build`, `last_seen_app_platform`, `last_seen_at`; hourly, best effort; migration `202612110001`) (PR open, branch `feature/app-build-last-seen`)
  - [x] 2. `scripts/app_build_adoption.py` (read only totals, go/no-go against 5%)
  - [x] 3. `app_update` notice kind in `send_anchor_notices.py` (`--target-build`, `--raise-date`, `--reminder`; first notice refused under 7 days lead) (PR #88; not yet sent live to a staging user)
  - [x] 4. Runbook Stage 2b (sequence) and draft R1 store release note
  - [ ] Adebayo: upload R1 to both stores with the release note; pick the raise date (at least 7 days after the first notice, reminder at 3 days)
- [ ] Task 14 production readiness
- [ ] Task 15 live proof, staff only
- [ ] Task 16 public cut-over
- [ ] Task 17 window close: PR C (retire card rail), mobile R2
- Follow-ups:
  - [ ] N7 ops payout script for frozen balances (needs a Master-sourced send core)
  - [ ] `off` mode does not stop queued account openings
  - [ ] Paystack `DELETE /dedicated_account/{id}` unverified (try on staging)
  - [ ] Inbound stamp duty on ₦10,000 credits vs the migration balance check (live proof)
  - [ ] Store builds unconfirmed; iOS `APP_STORE_URL` define for "Update now"
  - [x] Pre-existing dependency CVEs: starlette, python-multipart, black bumped (PR `chore/deps-security-bump`, SOP `docs/sop/2026-12-09-deps-security-bump.md`)
  - [x] python-jose (CVE-2024-33663 / GHSA-3qf3-8w2g-rqmx) and ecdsa (CVE-2024-23342): migrated JWT to PyJWT, tokens stay valid (PR 5 `chore/jose-to-pyjwt`, 2026-12-09, SOP `docs/sop/2026-12-09-jose-to-pyjwt.md`); deprecated Starlette 413/422 constants renamed
  - [x] Mobile (sim pass 2026-12-09), fixed on timpbills `main` 2026-12-09 (`64f7c7e`, `9a48010`, `ea3e13a`; SOP `docs/sop/2026-12-09-phase7-small-fixes.md`): Home card polls while opening; no "team will review" beside the retry banner; no "+ Fund" on a frozen wallet; PROFILE_INCOMPLETE error clears on edit; no "Amount delivered" on a failed bill. Not yet re-checked on a simulator
  - [x] Notices and DVA deactivation scripts got `--user-id` (PR `fix/phase7-small-fixes`, 2026-12-09); not yet run against staging
  - [ ] Staging: the fixed Anchor sandbox BVN is spent; L5 probes need a fresh BVN and KYC tail

## ✅ Anchor BaaS wallet, phase 1 foundations (merged 2026-12-02: #57 `9856ece`, env #58 `de69efd`)

Spec: `timp/docs/specs/2026-12-01-anchor-baas-design.md`. Plan: `docs/superpowers/plans/2026-12-01-anchor-phase1-foundations.md`. SOP: `docs/sop/2026-12-01-anchor-phase1-foundations.md`. No FE guide (no app-facing endpoint).
Phases: 1 foundations, 2 accounts, 3 money in + reconcile, 4 bills/refunds on book transfers, 5 Timpbills-to-Timpbills, 6 bank transfers out, 7 migration + cut-over.

- [x] PII encryption: AES-GCM key ring, blind index, Sentry redaction
- [x] Anchor client, fake, factory (GET retries only, failed transfer is a result, duplicate reference error)
- [x] Lookup-before-send book transfer helper (`safe_send`)
- [x] Signed webhook receiver `/webhooks/anchor` with dedupe and identity scrub
- [x] PR #57 merged, CI green
- [x] Staging: webhook registered in Anchor sandbox, secret + PII keys in `.env.staging.enc` (#58)
- [x] First delivery (dashboard Test event) captured; form `b64_of_hex` matched; `b64_of_raw`/`hex` removed (follow-up PR)
- [x] By-reference 404 shape probed (sandbox)
- [x] `book.transfer.initiated` / `.successful` payloads captured from the sandbox dashboard 2026-12-03 (`docs/research/anchor-phase4-book-transfer-events/`): pointer only, no amount; delivery to staging not yet seen
- [ ] `nip.inbound.completed` payload not yet captured: the sandbox has no NIP inbound simulation (dashboard "Simulate Transfer" is a book transfer); asking Anchor support
- [x] Phase 3 hardening from spec: sender IP allow-list (18.133.55.102) + confirm money events via Anchor API fetch before crediting (phase 3 branch; staging allow-list check pending)
- [x] Phase 2 accounts built (see section below)
- [x] Phase 3 closed on staging 2026-12-03 (see section below)
- [x] Phase 4 money out: merged to `develop` (#71, `4bf8d4f`, 2026-12-03) and live on staging (see section below); phases 5 to 7 still ahead

## 🟨 Anchor BaaS phase 2, accounts (merged 2026-12-02: #61 `2e5f82e`, staging flag #62 `bf8f00f`), production flag off

Plan: `docs/superpowers/plans/2026-12-02-anchor-phase2-accounts.md`. SOP: `docs/sop/2026-12-02-anchor-phase2-accounts.md`. Ledger: `timp/docs/ledgers/2026-12-02-anchor-phase2-accounts/`.

- [x] Task 0 sandbox probes A to G (duplicate create by email, list newest first, phone update refused after KYC, NUBAN at 0 s, freeze OTHER, metadata echoed, accounts by customerId)
- [x] Schema: `anchor_accounts` (lease, identity, BVN phone ciphertext), encrypted BVN/NIN + blind indexes, `bvn_phone` OTP purpose
- [x] Anchor client: customers, recovery lookup, TIER_2 verify, phone update, deposit accounts, account numbers, freeze
- [x] State machine `AnchorAccountService.advance` with lease, backoff, phone precheck, single notification
- [x] KYC: app BVN encrypted, L1 match, L4 in-use, fail closed, no overwrite, enqueue on pass; `/kyc/config.anchor_enabled`
- [x] Webhook handlers (`customer.identification.*`, `accountNumber.created`) + 2-minute sweep
- [x] App endpoints: `GET /account/bank`, phone re-verify start/confirm
- [x] Admin: user `anchor` block (masked BVN), review list
- [x] Deletion: freeze, row scrub, 5-year retention, daily `purge_expired_pii`
- [x] PR CI green, Opus whole-branch review fixed, merged (#61 `2e5f82e`)
- [x] Staging `ANCHOR_ENABLED=true` (#62 `bf8f00f`), deploy green
- [x] Journey captures (merged code, real Anchor sandbox, fake Dojah/SMS) + FE guide `docs/fe-integration-guide-anchor-accounts.md` (2026-12-02)
- [x] Mobile: data layer, BVN step fields, opening/phone/account card screens (timpbills `main` a5ed455..2f605f8)
- [x] Device run on staging: Dojah sandbox returns a full BVN and phone, but a fixed identity whose BVN differs from the test BVN typed, so L1 gives `id_mismatch` (C2 answered 2026-12-03)
- [x] Staging-only `DOJAH_SANDBOX_BVN_ALIASES` for L1 (#64 `6792288`, SOP `docs/sop/2026-12-03-dojah-sandbox-bvn-alias.md`); alias in `.env.staging` (#65 `b3311ad`)
- [x] Device smoke on staging to `active` (real Dojah selfie, real SMS to BVN phone, real Anchor sandbox; Providus NUBAN) 2026-12-03, captures in #63
- [ ] UI polish of the phase 2 screens (account ready, confirm phone) after Adebayo's device review 2026-12-03
- [ ] Not live yet: `kyc_rejected`, `phone_update_refused`, `needs_phone_input`, `id_missing` (sandbox approves everything)

## ✅ Anchor BaaS phase 3, money in + reconciliation (closed on staging 2026-12-03: #66 `51a135c`, #67, #68 `41d9cab`, #69 `c95eb4f`; device smoke passed), production flag off (L7)

Plan: `docs/superpowers/plans/2026-12-03-anchor-phase3-money-in.md`. SOP: `docs/sop/2026-12-03-anchor-phase3-money-in.md`. Ledger: `timp/docs/ledgers/2026-12-03-anchor-phase3-money-in/`.

- [x] Task 0 sandbox probes 01 to 23 (inbound list/fetch, 412 not found, book transfers not inbound, `/transactions` stale)
- [ ] Task 0B dashboard simulation into account ending 9098 + resend + subscription check (asked of Adebayo)
- [x] Task 1 schema: `wallets.provider`, `anchor_balance_drifts`, `reconciled_at`, webhook `attempts`/`last_error`
- [x] Task 2 Anchor client inbound fetch/list + fake
- [x] Task 3 `AnchorInboundService.apply` exactly once (two unique keys), `anchor_money_received` push + email (Opus reviewed)
- [x] Task 4 webhook allow-list, single-commit dispatcher, 2-minute replay sweep (Opus reviewed)
- [x] Task 5 5-minute reconciler, drift list, backstop, Master float alert, provider flip + backfill (Opus reviewed)
- [x] Task 6 admin drift list + acknowledge, `receiving_enabled`
- [x] Whole-branch Opus review; fix wave (DVA guard `WALLET_ON_ANCHOR`, backstop for every active account)
- [x] PR CI green, merged by Adebayo (#66 `51a135c`, 14:43 WAT)
- [x] Task 10: staging captures + FE guide `docs/fe-integration-guide-anchor-money-in.md` (partial live: money-in credit, push, drift/admin and `WALLET_ON_ANCHOR` still NOT verified live)
- [ ] Task 10 gaps: one NIP inbound (needs a dashboard or Anchor-support route); staging backfill of test user 1 + ₦500 simulation for the drift and 409 paths
- [x] **Gap fixed (2026-12-03, #68 `41d9cab`):** credit Payment-type inbound (VirtualNuban, `transaction.created`) plus a `/payments` backstop; verified live on staging (replay credited user 1 once, fresh ₦100 credited in ~2 s with push + email, drift recomputed in place), FE guide captures 16 to 23
- [ ] **Production gate (#68 Opus I3):** written confirmation from Anchor that one transfer never appears as both an InboundNIPTransfer and a Payment
- [x] Admin drift list + acknowledge capture: SIMULATED via the local test client (no staging admin account; Adebayo: "simulate the admin capture"), captures A-01 to A-11, PR `docs/anchor-phase3-admin-drift-capture`
- [ ] Staging-live admin capture, if a staging admin account is ever created (needs Adebayo's OK)
- [x] Allow-list verified live (Anchor 18.133.55.102 passes behind the staging proxy); drift raised live on staging
- [x] Task 11: device smoke PASSED 2026-12-03 20:33 WAT on staging APK `1.2.7+10-staging-4aae198` (Adebayo: "All passed"): A (₦200, Fund page, history, receipt with no Session ID), B (app open: balance updated by itself on Home), C (app in background: PIN or biometric before the balance, no logout), D (one email per credit). Two sandbox ₦100 credits:
  - go A: payment `17963261586500-anc_py`; webhook about 41 s late; credit ₦200 → ₦300 at 20:30 WAT; push + email 20:30:08 WAT
  - go B: payment `17963263280211-anc_py`; webhook about 12 s; credit ₦300 → ₦400 at 20:32 WAT; push + email 20:32:22 WAT
- [ ] Follow-up: Anchor webhook latency varies (1 to 41 s seen on staging 2026-12-03); the 5-minute reconcile `/payments` backstop covers a webhook that never arrives. Not a code change; watch it in production
- [x] Follow-up (phase 4): the open ₦500 book-transfer drift on test user 1 (drift `ecf375be`, diff 50000 kobo): phase 4 Task 0 found its source is our sandbox probe account, not Master; under strict L12 (Adebayo 2026-12-03, "(a) Master only") it is an acknowledged staging-only drift
- [ ] Live verification: live ₦10,000 inbound (levy, must equal `amount - fee` or it fails closed), then the production flag (phase 4). Allow-list behind the proxy: done. `nip.inbound.completed` payload: not produced by the sandbox
- Deferred minors: see the ledger and the PR body

## 🟨 Anchor BaaS phase 6, bank transfers out by NIP (CLOSED pending merge of the closing docs PR; merged to `develop` 2026-12-08, #78 `ca625fa`, live on staging with `anchor_bank_out_enabled` on), production flag off, the switch defaults off

Plan: `docs/superpowers/plans/2026-12-09-anchor-phase6-bank-out.md` (approved 2026-12-08 19:35 WAT, N1 to N7 defaults, lead amendments R1 to R5). SOP: `docs/sop/2026-12-09-anchor-phase6-bank-out.md`. Ledger: `timp/docs/ledgers/2026-12-09-anchor-phase6-bank-out/`. Probes: `timp/docs/research/anchor-sandbox-captures/2026-12-09-phase6/`. FE guide: `docs/fe-integration-guide-anchor-bank-out.md`. Captures: `docs/fe-integration-captures/anchor-phase6-staging/`.

- [x] Task 0 sandbox probes + one read-only staging `webhook_events` look: sandbox NIP completes in about 1 s and debits at create (no hold); real `nip.transfer.*` webhooks reach staging (relationship `transfer`); name enquiry never fails in sandbox; `SYSTEM_UNAVAILABLE` seen
- [x] Task 1 schema: `bank_transfer` / `transfer_fee` / `levy` types, `BookPurpose.fee`, `anchor_nip_transfers`, `anchor_counterparties` (migration `202612090001`)
- [x] Task 2 Anchor NIP client, fake, `send_nip_transfer_safely`, `GET /transfers/banks`, `POST /transfers/bank/resolve` (Timpbills numbers routed free)
- [x] Task 3 send: 3 free per day (bank transfers only, Lagos midnight), then ₦10 fee by book debit first; ₦50 stamp duty levy row from ₦10,000; shared daily limit with P2P; `FEE_CHANGED` (Opus reviewed, fixes folded into Task 4)
- [x] Task 4 `settle_nip` (webhook, sweep, create COMPLETED), NIP webhooks, 2-minute sweep, orphan-fee sweep, reconciler skip, notifications, NIP return credit excluded from inbound (Opus reviewed + security scan, 1 fix round)
- [x] Task 5 preview + send endpoints, wallet `bank_transfers_enabled`, admin NIP list, reportable, staging script `scripts/simulate_nip_outcome.py` (Opus reviewed)
- [x] Task 6 whole-branch Opus review, PR #78 CI green, merged 2026-12-08 (`ca625fa`), deployed to staging
- [x] Mobile Tasks 7 to 9 (data layer, screens, history/detail) on timpbills `main` (`39deb5f..0f07637`)
- [x] Task 10 staging captures [P6-01] to [P6-84] + FE guide `docs/fe-integration-guide-anchor-bank-out.md` (2026-12-08; PR `docs/anchor-phase6-fe-guide`): five live NIP sends settled by real webhooks, free/₦10/duty previews, `FEE_CHANGED`, 402 with duty, replays, throttle, simulated reversals with the fee refund row
  - [ ] Not verified live: failed after accept and levy refund (no pending row on the sandbox; the simulator refuses `failed` on a completed row), declines, `BANK_UNAVAILABLE`, `TX_IN_FLIGHT`, switch off, name enquiry miss, daily limit error, push (no device on test user 2)
  - [ ] Staging drift on test user 2 (mirror about ₦160 above Anchor, about ₦110 more after the Task 11 reversal on 2026-12-08) from the simulated reversals and the sandbox not taking duty: expected (L20), not acknowledged (no staging admin)
- [x] Task 11 iOS simulator pass on staging (2026-12-08, user 2): options sheet on/off, bank search + name, Timpbills number routed to P2P, ₦100 free with note, webhook settle + email, 4th send ₦10 fee + "Transfer fee" row, double tap sends once, low balance (inline and fee-inclusive), detail rows, report, simulated `reversed` with fee refund + email PASS; notes in `docs/fe-integration-captures/anchor-phase6-staging/sim-pass-2026-12-09.md`
  - [ ] Not on the sim: ₦10,000 stamp duty (balance; API captures [P6-32] to [P6-35]), daily limit (tier 1 limit above the balance), "Transfer on its way" pending state (sandbox settles at once)
  - [ ] Push popup and sound: needs a real device (optional, Adebayo)
- Follow-ups from Task 10:
  - [ ] `scripts/simulate_nip_outcome.py` needs `PYTHONPATH=/app` under `docker exec` on staging (fails with `No module named 'app'` otherwise); fix the script's import path or the SOP command
- Follow-ups from Task 11 (mobile, not blocking):
  - [x] Confirm sheet fee copy hardcoded "3 free" and "₦10": fixed on mobile `main` (`9a48010`), copy now reads the fee and duty from the preview; the free-per-day count is no longer shown (the preview has no such field)
  - [x] "Free transfers left today: N" counted before this transfer: now "Free transfers left after this one: N" / "This is your last free transfer today."
  - [x] Bank search aliases ("guaranty" finds GTBank), mobile `9a48010`
  - [x] Low balance on transfers said "purchase": mobile now uses its own transfer copy for `INSUFFICIENT_BALANCE`. The server message (`INSUFFICIENT_BALANCE_MESSAGE`, pinned by `tests/api/test_p2p_send.py`) still says "purchase"; reword it on the server if bills and transfers get separate messages
  - [x] Two report buttons on the detail page: one entry point, the footer "Report issue" (real report sheet for transfers, support email for everything else), mobile `ea3e13a`
  - [x] Detail page load: found the cause (the view started a new fetch on every rebuild), fixed in `ea3e13a`. The one 6 s load was not reproduced, so a slow server answer is not ruled out
- [ ] Moved to phase 7 live proof (R2): ₦100 + ₦10,000 live NIP (N7), Anchor's ₦50 fee source, stamp duty mode (N4, R3), recipient statement text (N6), and one failed-after-pending or reversed live transfer to confirm the return credit shape (R5-p6)

## ✅ Anchor BaaS phase 5, Timpbills to Timpbills transfers, request money, reports (DONE on staging 2026-12-08: #73 `641e32f`, #74, #75, #76; staging `92efeaf`), production flag off (L15)

Plan: `docs/superpowers/plans/2026-12-08-anchor-phase5-p2p.md`. SOP: `docs/sop/2026-12-08-anchor-phase5-p2p.md`. Ledger: `timp/docs/ledgers/2026-12-08-anchor-phase5-p2p/`. FE guide: `docs/fe-integration-guide-anchor-p2p.md`.

- [x] Backend Tasks 1 to 9 (lookup, free send, requests, reports, limits, admin list) merged in #73 (`641e32f`, 2026-12-08)
- [x] Mobile Tasks 10 to 14 on timpbills `main` (`31c3eda..4cbbdb3`)
- [x] N11 staging link script with mirror backfill (PR #74, merged); test user 2 linked to probe B on staging 2026-12-08, mirror equal to Anchor, no drift
- [x] Task 15 staging captures [P5-01] to [P5-86] + FE guide (live only, gaps labelled; PR #75 merged 2026-12-08)
- [ ] Not verified live: lookup throttle and third-party report (no third account), daily limit, over cap, request expiry, stale `recipient_ref`, admin list/resolve, `TX_IN_FLIGHT`, `PAYMENT_DECLINED`, `PAYMENTS_UNAVAILABLE`, late completion
- [x] Task 16 simulator pass on staging (2026-12-08): send by phone and account, confirm sheet, history, double tap, report, cancel request, tier page PASS; notes in `docs/fe-integration-captures/anchor-phase5-staging/sim-pass-2026-12-08.md`
  - [ ] Not on the sim: user 2 "Received from", request paid, request declined (user 2 cannot sign in on the app; covered by DB check and Task 15 API captures)
  - [ ] Push popup and sound: needs a real device (optional, Adebayo)
- [ ] L15 production gate
- Follow-ups from phase 5 (not blocking staging; the first two gate prod):
  - [ ] Postgres two-session concurrency test (opposite-direction lock order, two-session request pay) (F10)
  - [x] Ops email for new transfer reports (R10), PR 3 `fix/ops-notifications-and-config` (2026-12-09), SOP `docs/sop/2026-12-09-ops-notifications-and-config.md`
  - [ ] App: sign in applies the sign up password rules (`login_page.dart:174`); check "not empty" only
  - [ ] App: dead end after "Send request" (`context.go` at `money_request_create_page.dart:103`, also push deep links); use `pushReplacement` or a Home fallback
  - [ ] App: two report buttons on P2P tx detail; make the footer open the real report sheet and drop the in-card row
  - [ ] 402 copy says "purchase" on transfers
  - [ ] App: no message below the ₦50 minimum; no "Transfers" history filter chip
  - [ ] App: no foreground push banner; test user 2 has no push token
  - [ ] Minor: no confirm prompt on cancel request; Home tier pill shows "Tier —" while loading

## 🟨 Anchor BaaS phase 4, money out (merged to `develop` 2026-12-03, #71 `4bf8d4f`, live on staging), production flag off (L16)

Plan: `docs/superpowers/plans/2026-12-04-anchor-phase4-money-out.md` (approved 2026-12-03 21:12 WAT, "Approve, A + L12 yes"). SOP: `docs/sop/2026-12-04-anchor-phase4-money-out.md`. Ledger: `timp/docs/ledgers/2026-12-04-anchor-phase4-money-out/`. Probes: `timp/docs/research/anchor-sandbox-captures/2026-12-04-phase4/`.

- [x] Task 0 sandbox probes (31 captures): 201 even when FAILED, 404 unknown transfer, lowercase references only, freeze/unfreeze, `GET /transfers?accountId=` exists; per-account limit probe skipped (Master float too low)
- [x] Task 0 staging check: no `book.transfer.*` delivered for API transfers (account.frozen/unfrozen were)
- [ ] Open question 3: Adebayo's dashboard book transfer from Master + Resend, then re-check staging delivery
- [x] Task 1 schema: `anchor_book_transfers` outbox, `reward`/`reward_clawback` tx types, kill switch app setting `anchor_money_out_enabled`
- [x] Task 2 Anchor client: `get_transfer`, parties, `start_attempt`, `AnchorSendUnknown`
- [x] Task 3 `AnchorMoneyService` debit, staged credit, settle, external credit (Opus reviewed, 2 fix rounds)
- [x] Task 4 purchases (8 types incl. gift cards) by user -> Master book transfer before VTPass/Sogo (Opus reviewed)
- [x] Task 5 refunds through `refund_router` (6 sites) and referral rewards/clawbacks as Master <-> user transfers (Opus reviewed, 1 fix round)
- [x] Task 6 `book.transfer.*` webhook, one-minute outbox sweep, 24 h failed-debit revisit, `apply_anchor_book_transfer.py` (Opus reviewed, 1 fix round)
- [x] Task 7 card top up off for `anchor` wallets (409 + L2 guard), reconciler skips in-flight `sending`, admin outbox list + retry (Opus reviewed)
- [x] Whole-branch Opus review + one fix wave (outbox-paused alert, honest in-flight 409, reversed late debits, reconcile skips only `sending`)
- [x] PR CI green and merged by the lead on Adebayo's word (#71, merge `4bf8d4f`, 2026-12-03)
- [x] Anchor debit re-checks the tx is still pending under a row lock before sending (PR #160 `fix/anchor-debit-pending-recheck`, merged 2026-12-10, `fe6a06b`, Opus approved; SOP `docs/sop/2026-12-10-anchor-debit-pending-recheck.md`); on staging, production pending
- [x] Task 11 staging captures [P-01] to [P-20] + FE guide `docs/fe-integration-guide-anchor-money-out.md` (live only, gaps labelled; 2026-12-03)
- [ ] Not verified live (needs approval or a setup): gift card purchase from Anchor (user 1 holds ₦300, cheapest card ₦16,995), `ACCOUNT_FROZEN` (freeze a test user), `PAYMENTS_UNAVAILABLE`, rewards/clawbacks, refund `processing` state
- [ ] Ops script polish: longer id tails, no `PYTHONPATH` footgun
- [ ] Task 12 device smoke on the staging APK
- [ ] Before prod: partial unique index refund-per-original; DVA inflow on `anchor` wallet flag + ERROR; book transfers in the reconciler backstop (`GET /transfers?accountId=`)
- [ ] L16 production gate: live ₦10,000 inbound, live ₦100 bill + forced refund on a staff account, Anchor per-account limit raised, Master float, app release hiding card funding in both stores
- [ ] Open decision (Adebayo): push or message when a card charge lands on an `anchor` wallet (tx closed failed + `needs_ops_review`, ops refunds the card)
- [ ] L3 option A executed in phase 7 (no-BVN users browse only; card rail and PendingBillIntent deleted)
- Deferred minors: see the ledger (triage table in the final review entry) and the PR body

## ✅ Production release 2026-12-16 (backend #209, console marketing #24)

SOP: `docs/sop/2026-12-16-prod-release-switches.md`. Merging `develop` into `main` auto deploys production.

- [x] #204 production Sogo live keys and live base URL (`https://api.sogo.africa/v1`)
- [x] #205 gift card markup 2% (staging and production); betting fee stays 0
- [x] #206 first live Sogo purchase recorded (Sogo marked it failed, customer refunded in full) and the webhook release step
- [x] #207 production env: `ANCHOR_ENABLED`, `BILL_SHOWMAX_ENABLED`, `BILL_JAMB_ENABLED` set to false; `AML_COUNTERPARTY_HASH_KEY` added (never change it)
- [x] Production count of tier 0/1 wallets above the new ₦200,000 cap: 0 (Adebayo, 2026-12-16; rerun if the release slips weeks)
- [x] Database backup taken before the release (17:01 and 17:09 WAT)
- [x] Release `develop` to `main` (#209, deployed 23:27 WAT); broadcast worker healthy
- [x] Release the admin console (marketing #24); Adebayo signed in
  - Released with `git merge -s ours origin/main` on a release branch, because `main` had reverted PRs #4 to #6
- [x] `/webhooks/sogo` answers and the webhook is on again in the Sogo dashboard
- [x] Betting and ePIN switched on (#210); ePIN bought and delivered on the Sogo sandbox first
- [x] Nightly backup fixed (#211): production had none; verified by a manual run and two crontab lines
- [ ] Store app 1.2.7 checked against the new server (sign in, balance, one small purchase)
- [ ] Live delivery on production: gift card, betting, ePIN (needs a new app build)
- [ ] After the next staging deploy, `crontab -l` still shows both backup lines
- [ ] Backups off the server, an alert for a missed night, one restore rehearsal
- [ ] CI: a `develop` into `main` pull request should not start a staging deploy

Rule that holds after release: do not set `min_app_build_*` (would block the 1.2.7 app's purchases) or `anchor_rollout`.

## 🟨 Gift cards on Sogo (merged to `develop` 2026-11-27, #47 `474b432`), on staging with sandbox keys; production pending

Spec: `docs/superpowers/specs/2026-11-27-sogo-gift-cards-design.md`. SOP: `docs/sop/2026-11-27-gift-cards-sogo.md`.
FE guide: `docs/fe-integration-guide-gift-cards.md`. Buy only; selling is out of scope (Sogo invite-only).

- [x] Settings, `gift_card` tx type + migration, service flag `gift_card`
- [x] Sogo client, fake, webhook signature (`app/integrations/sogo/`)
- [x] Catalogue, pricing (markup env, default 0), quote, allow-lists
- [x] Wallet purchase: live price check, velocity limits, per-user lock, uuid5 Idempotency-Key
- [x] Finalise outcomes, store codes, refund-as-row with `refund_reference`, full admin masking
- [x] Signed webhook `/webhooks/sogo`, dedupe with reprocess, VTPass guard
- [x] Reconcile sweep with the 404 replay rule, pending-code sweep, admin requery
- [x] Live captures of the local app with the FAKE Sogo client (35)
- [x] Sogo sandbox keys, staging env + webhook registration (#52, 2026-11-29)
- [x] Catalogue parser fixed for Sogo's real shape (#53 `cc3d666`, 2026-11-30)
- [x] Sandbox captures on staging: catalogue, quotes, purchase to success via real webhook, purchase errors (`docs/captures/gift-cards-sandbox/`, 2026-11-30)
- [ ] Sandbox refund and stays-processing outcomes: tried 2026-11-30, Sogo's simulation did not trigger (3 buys all completed); waiting on Sogo's answer
- [ ] Code retrieval verified against live Sogo (sandbox cannot: webhook has no codes, GET always 404; confirmed 2026-11-30)
- [x] Production: live keys and base URL (#204), 2% markup (#205)
- [ ] Production: a live purchase that is DELIVERED (the 2026-12-16 test failed at Sogo and was refunded; ask Sogo why)
- [ ] Production: confirm Sogo KYB and Agent Tier status

## ✅ New VTPass services: released to production 2026-11-18 (#45, `0b33a6f`)

Spec: `docs/superpowers/specs/2026-10-31-new-vtpass-services-design.md` in `timpbills-backend`.
SOP: `docs/sop/2026-10-31-new-vtpass-services-backend.md`. FE guide: `docs/fe-integration-guide-new-services.md`.
NECO and all insurance are out of scope (Adebayo, 2026-10-31).
Released to production 2026-11-18 with #45. Production flags (#44): WAEC result checker and international airtime ON; Showmax and JAMB OFF (VTPass: not available on our account); WAEC registration shows as unavailable. Showmax visible fee (#42) built but dormant. iOS staging smoke passed; Android smoke and the first live international airtime purchase are Adebayo's.

- [x] Prove quantity amount behaviour against sandbox (`translate_response`) (waec quantity 2; registration capped at 1)
- [x] `tx_type_enum`: add `education`, `international_airtime`
- [x] `delivered_items` extraction, persisted in `apply_provider_result` (with `purchased_code` fallback)
- [x] `delivery_issue` flag (logged at ERROR; whether it alerts ops is unconfirmed)
- [x] Mask delivered items in admin APIs, logs, Sentry and `webhook_events`
- [x] `GET /bills/services` with env flags (all off by default)
- [x] Showmax: plans, purchase, voucher email (backend)
- [x] Education: products, JAMB validate, purchase, PIN email (backend)
- [x] International airtime: countries, operators
- [x] International airtime: variations and purchase (Task 9, 2026-11-01, SOP `docs/sop/2026-11-01-intl-airtime-purchase.md`)
- [ ] International airtime: staging smoke (needs merge, staging flag, and a way to price on the sandbox)
- [ ] International airtime: one real purchase approved by Adebayo, before the production flag
- [x] Money-path fixes from the whole-backend review: nested status on `000/044`, webhook with no items stays processing, permanent plan lookup failure maps to 503, `TX_IN_FLIGHT` carries `details.reference`, Showmax phone normalised, generic failure email copy
- [x] SOP written
- [x] FE integration guide: sandbox VTPass bodies plus app-level shapes captured from the running app with the FAKE provider (39 captures, `docs/captures/new-services/`, 2026-10-31). Still not captured: pending path, real crash after debit, non-empty `unavailable_services`, email/push delivery, Showmax voucher
- [x] Task 18: run the app and capture the endpoints, update the FE guide (fake provider, not sandbox)
- [ ] Admin console: new types, masked items (`timpbills-marketing`)
- [ ] Mobile screens (Tasks 10 to 17)
- [x] Showmax pricing decided: fee dropped for launch, priced at plan price, VTPass fee absorbed (`fee` `0.00`)
- [ ] Production: VTPass answers "Service is Not Valid" for `showmax`, `jamb`, `waec-registration`; confirm live availability with VTPass before enabling those flags (`waec` result checker is not affected)

Deferred follow-ups
- [ ] Pre-existing: `KycCapExceeded` on the refund credit rolls the refund back after the tx is already failed (user loses money; needs own fix)
- [ ] Showmax webhook / `purchased_code` voucher shape unverified
- [ ] Mask `serial` in `app/utils/masking.py` (admin detail returns it in clear)
- [ ] Reconcile the electricity token (`meta.token` is only written in the sync path)
- [ ] No age cap or alert on an unknown nested VTPass status (requeries forever)
- [ ] PINs and vouchers travel as Celery args; pass the reference instead
- [ ] Redis sentinel key loss at `app/services/idempotency_service.py:108` can allow a second debit
- [ ] Rolling deploy: old images raise `LookupError` on `education` rows once any exist; enum downgrade is a no-op

## ✅ VTPass ambiguous-code refunds: #43 merged 2026-11-02, released 2026-11-18

SOP: `docs/sop/2026-11-01-vtpass-ambiguous-refund.md`. Captures: `docs/captures/vtpass-ambiguous-codes/`.

- [x] Sandbox capture of `083`, `014`, `015` and the empty 200 body
- [x] `translate_response`: pending by default, only documented final codes fail
- [x] Request rejections final on `/api/pay` only (`pay_response`)
- [x] `015` refunds after 30 minutes from the first `015`, never for an acknowledged or undebited purchase
- [x] Held purchases keep requerying; ops alerted once past 6 hours, never failed or refunded
- [x] Pay 4xx refunds only on a code that proves failure
- [x] `_post_pay` resends only when the connection never opened
- [x] Unreadable 200 is temporary, not permanent
- [x] ERROR log for a delivery after a refund
- [ ] Merged to `develop`, staged, released to production
- [ ] VTPass confirms the `015` bound and the meaning of `083` on `/api/pay`

## 🟨 Passwordless biometric sign in - backend complete, device smoke pending (branch `feature/biometric-passwordless-login`, 2026-11-27)

Spec: `docs/specs/2026-11-27-biometric-passwordless-login.md` (`timp` workspace). SOP: `docs/sop/2026-11-27-biometric-passwordless-login.md`. FE guide: `docs/fe-integration-guide-biometric-login.md` (104 live captures, redacted to placeholders, `docs/fe-integration-captures/biometric-login/`). Flag `AUTH_BIOMETRIC_LOGIN_ENABLED` defaults off. PR to `develop` not merged.

Backend (commits `1490a78..212cec0` plus docs):
- [x] **B1** `key_id`, `enrolled_at`, `last_login_at` (migration `202611270001`), flag, status GET, `key_id` on enroll and unlock (`fe64deb`)
- [x] **B2** Login service: v2 signed message, same gates as `/auth/login`, 5-failure pause, 30 day inactivity, L10 re-checks, `bio_pay_block` (`78273d1..bb0e66d`)
- [x] **B3** `login/challenge` and `login` endpoints, verified-pair rate limits, `PIN_REQUIRED` on `/verify`, `/me.biometric_login_available` (`dbbd358`)
- [x] **B4** `BIOMETRIC_SIGN_IN` alert (push, email) and "This was not me" endpoint (`591a02e`, `c5d21a2`)
- [x] **B5** Logout keeps the key when the flag is on; admin email change revokes (`212cec0`)
- [x] **B6** Live captures, FE guide, SOP, checklist (this entry)
- [x] Opus whole-diff review; fix wave 2026-11-27: `require_pin_token` enforces the first-payment PIN on every money route, block set before the gate-routed return, `_expire_row` scoped, atomic pause counter, per-route limiter body (`14b6ea3`, `9cb1ca3`), captures re-run and redacted
- [x] I2 fixed: first-payment block bound to the biometric sign-in session (`bsid` claim, key `bio_pay_block:{uid}:{bsid}`), branch `fix/biometric-pin-block-session` (`7979f4e`)
- [x] Known gaps closed 2026-12-02, branch `fix/biometric-known-gaps` (PR to `develop`): bound block fails closed (`bio_pay_ok:{uid}:{bsid}` marker, no 30 day lapse) (`dcffaca`); enrol lifts its own block (`519110b`); millisecond `iat_ms` revocation compare, same-second sign in after a revoke works (`eb86413`); rotation racing a revoke is refused (`d4e1c7e`); live captures 121 to 133
- [ ] Unbound block residual (gate-routed follow-on session, cleared by a PIN in any session): parked, needs the OTP flow to carry a `bsid`
- [ ] Merge to `develop` (alembic head conflict with `feature/sogo-gift-cards` `202611270100_add_gift_card_tx_type.py`, both on `202610310100`: whichever merges second re-parents `down_revision`)
- [ ] Staging: flag on; set `MARKETING_BASE_URL` to the staging marketing origin (default would link to prod), CORS must include the final marketing origin
- [ ] Production: flag on, only after device smoke

Mobile (`timpbills`, branch `feature/biometric-passwordless-login`; tasks in progress, see the mobile plan):
- [x] M1 prefs, install marker, session service keeps the key
- [x] M2 repository, DTOs, controller `signIn`
- [x] M3 login screen button, dead-session card button
- [x] M4 sign-out sheet choice, enrol warning, `PIN_REQUIRED` handling, re-enrol copy (committed on the mobile branch)
- [ ] Follow-up: swap repository test bodies for the new redacted live captures (placeholders replace ids and signatures)

Marketing (`timpbills-marketing`, branch `feature/biometric-not-me-page`):
- [x] "This was not me" page (`163e71d`)
- [ ] Production env `NEXT_PUBLIC_API_BASE` set to `https://api.timpbills.com/api/v1`

Device smoke (required before production, none done yet):
- [ ] iPhone Face ID: enrol, sign out, biometric sign in
- [ ] Android fingerprint: same
- [ ] Add a fingerprint or face, confirm the button is hidden and the note shows
- [ ] Password reset on another device, confirm the 404 path
- [ ] Reinstall requires password
- [ ] Alert push and email received; "This was not me" link works end to end

## Wallet funding (`/api/v1/wallet`) - in progress

Auth: bearer access token; money ops also require `X-Pin-Token` +
`Idempotency-Key`.

- [x] **Absorb Paystack card funding fee - `POST /wallet/fund`** (2026-09-15)
  - [x] Charge exactly the entered amount (`gross_kobo = int(amount * 100)`);
        user pays no fee (`fee = 0.00` on tx + response)
  - [x] Removed `_calculate_fee`; `PAYSTACK_CARD_FEE_*` retained-but-unused in config
  - [x] Server-side minimum `WALLET_MIN_FUND_NAIRA = 100` -> `422 AMOUNT_TOO_LOW`
        (checked before idempotency slot / Paystack call)
  - [x] Webhook card `charge.success` records `paystack_fee` in transition context (reporting only)
  - [x] Tests: `test_wallet_fund.py` (+2), `test_webhooks_paystack.py` (+1), all green
  - [x] SOP: `2026-09-15-absorb-paystack-card-funding-fee.md`
  - [x] FE guide: `fe-integration-guide-wallet-funding.md` (captured-live)
- Note: bank-transfer (DVA) funding already absorbs its fee; no
  wallet-to-bank withdrawal path exists. Funding is a cost center recovered
  via bill-payment margins.

## Admin console API (`/api/v1/admin`) - in progress

Auth: opaque admin session cookie (`require_admin`) + double-submit CSRF
(`require_admin_csrf`) on writes.

- [x] Manual refund trigger - `POST /admin/refunds/{reference}/trigger`
- [x] Resend verification email - `POST /admin/users/{user_id}/resend-verification-email`
      (SOP: `2026-08-29-admin-resend-verification-email.md`)
- [x] Refunds list - `GET /admin/refunds`
- [x] Overview metrics - `GET /admin/overview`
- [x] Transactions list - `GET /admin/transactions`
- [x] Transaction detail - `GET /admin/transactions/{reference}`
- [x] Transaction requery - `POST /admin/transactions/{reference}/requery`
- [x] Users list - `GET /admin/users`
- [x] User detail - `GET /admin/users/{user_id}`
- [x] Notifications list - `GET /admin/notifications`
- [x] **Edit basic user info - `PATCH /admin/users/{user_id}`** (2026-09-12)
  - [x] `AdminUserUpdateRequest` schema (`extra="forbid"`, all optional, PATCH semantics)
  - [x] `AdminService.update_user` (name/email/phone + verified-flag + token-revoke side effects)
  - [x] Error mapping: NO_FIELDS 400 / USER_NOT_FOUND 404 / *_ALREADY_IN_USE 409 / INVALID_PHONE 422
  - [x] PII-safe audit log-line (changed field NAMES only)
  - [x] Tests: `tests/api/test_admin_update_user.py` (10 cases, green)
  - [x] SOP: `2026-09-12-admin-edit-user-basic-info.md`
  - [x] FE guide: `fe-integration-guide-admin-edit-user.md` (captured-live)

## Ops / infra fixes

- [x] Celery beat healthcheck fixed (add `procps`/`pgrep` to runtime image; beat was cosmetically unhealthy) + beat `start_period` (2026-09-15)
  - [x] SOP: `2026-09-15-beat-healthcheck-procps.md`

## Security hardening

- [x] Scoped tokens (money-ops pin_token, pin_setup) rejected as `Authorization: Bearer` (2026-10-13)
  - [x] `get_current_token_claims` 401 `INVALID_TOKEN` when a `scope` claim is present
  - [x] Tests: `tests/api/test_pin_token_not_bearer.py`; SOP: `2026-10-13-reject-pin-token-bearer.md`; FE guide: `fe-integration-guide-pin-token-bearer.md`
  - [ ] Confirm mobile never sends pin_token as a bearer
- [x] API docs (Swagger/ReDoc/OpenAPI) disabled on staging + production, local-only (2026-09-15)
  - [x] `Settings.docs_enabled`; `main.py` gates the three doc URLs
  - [x] Tests: `tests/core/test_docs_gate.py`; SOP: `2026-09-15-disable-swagger-docs-staging-prod.md`
- [x] KYC fake provider gated to dev/test — closes KYC/AML bypass where a missing
      `DOJAH_API_KEY` in prod silently approved every BVN/NIN upgrade (2026-09-30)
  - [x] Dojah factory env-allowlist + `FakeKycInEligibleEnvError` (mirrors Termii/Paystack)
  - [x] Boot-time fail-fast: `Settings._refuse_fake_kyc_outside_dev`
  - [x] Tests: `tests/integrations/dojah/test_factory.py`, `tests/core/test_config_kyc_fail_fast.py`
  - [x] SOP: `2026-09-30-kyc-fake-provider-env-gate.md`
  - [ ] Deploy prerequisite: confirm non-empty `DOJAH_API_KEY` in `.env.staging` / `.env.production`
- [x] Phone-change confirm OTP compared with `hmac.compare_digest` (2026-09-30)
- [x] Rate-limit counters in shared Redis, not per-worker memory (2026-10-13)
  - [x] `build_limiter` + `RATELIMIT_STORAGE_URI`; tests pin `memory://`
  - [x] Tests: `tests/core/test_limiter_storage.py`; SOP: `2026-10-13-limiter-redis-storage.md`
  - [ ] Staging burst check of 429 + `Retry-After` after deploy
- [x] Password-reset code by SMS + verified email; channel isolation; per-account cooldown (2026-10-13, branch `fix/password-reset-email-delivery`)
  - [x] Root cause: Termii DND route rejected `C-Alert` sends carrier-side (not our request); app implied email delivery that never existed
  - [x] Tests (9 new) + live captures; SOP `2026-10-13-password-reset-email-delivery.md`; FE guide `fe-integration-guide-password-reset-delivery.md`
  - [ ] Merge to develop, staging smoke (phone + email identifier), then develop to main
- [x] Signup survives a failed verification code send: 503 `OTP_SEND_FAILED`, register retry with same email + phone + password resumes, SMS failure after email verify no longer 500s (2026-12-10, branch `fix/register-otp-send-failure`)
  - [x] Root cause: register committed the user, then the email send raised (500); retries hit 409 USER_ALREADY_EXISTS (staging request `cf9ab1afc12c48f4a80ce8925cd3fcb6`)
  - [x] Tests (13 new, written failing first) + 11 live captures; SOP `2026-12-10-register-otp-send-failure.md`; FE guide `fe-integration-guide-register-otp-send.md`
  - [x] `.test` email refusal checked: intended (EmailStr special-use domains, 422)
  - [x] PR #162 to develop, CI green, merged 2026-12-10 (`2fb91e7`); on staging, production pending
  - [ ] Staging retry check
  - [ ] Mobile: keep the form filled on 503; countdown on `email_otp_sent: false`
  - [x] Opus review: merge as is; Low 1 (409 timing) fixed with a dummy verify, Low 3 wording corrected
  - [ ] Low 2 follow-up: keep the OTP row on an ambiguous provider error (timeout), delete only on a clear rejection

## Session resilience (backend) - released to production 2026-11-18 (PR #28, with #29)

Branch `fix/session-resilience` (rebased on develop 2026-10-10); spec `docs/superpowers/specs/2026-10-03-session-resilience-and-token-receipt-design.md`.

- [x] **C. Refresh rotation reuse interval** (`/auth/refresh`, `/auth/pin-login`)
  - [x] 60s grace cache `refresh_grace:{user}:{old_jti}`; `REFRESH_REUSE_GRACE_SECONDS`
  - [x] Save new pair before revoking old jti; `revoke_all` clears grace; `tokens_revoked_at` enforced on grace path
- [x] **F. Rate limiting**
  - [x] 429 -> standard envelope, `RATE_LIMITED`, `Retry-After`
  - [x] `/auth/pin-login` bucketed by verified refresh-token `sub` (fallback IP)
  - [x] Scoped trusted-proxy list (never `*`) in prod compose
  - [x] Fix staging boot crash: gunicorn 23 rejects the CIDR in `FORWARDED_ALLOW_IPS`; moved to `TRUSTED_PROXY_IPS` via `app/core/gunicorn_worker.py` (#29, develop `62f7d24`, staging deployed 2026-10-12); SOP `2026-10-12-gunicorn-trusted-proxy-cidr.md`
  - [x] Confirm real client IP in logs on staging after deploy (2026-10-13: access log shows caller's public IP; forged leftmost XFF ignored)
  - [ ] Same on prod after the `develop`→`main` release (prod still trusts loopback only: all users share one limiter bucket until then)
  - [x] API port published on loopback only (#26 develop, #27 main 4c51ba7, verified live 2026-10-03); SOP `2026-10-03-api-port-loopback.md`
- [x] Electricity `customer_name` in `tx.meta` (best-effort from meter-validation cache; no address)
- [x] SOP: `2026-10-03-session-resilience-backend.md`
- [x] Mobile changes (A, B, D, E, G, H), share fix and electricity receipt UI (separate repo, pushed 2026-10-03, v1.2.4+7)
  - [ ] Mobile device smoke (iOS + Android) before Play/App Store upload

- [x] Sessions revoked on credential change (2026-10-13, PR #34)
  - [x] `reset_password` stamps `tokens_revoked_at` (access tokens were surviving a reset)
  - [x] `/pin/change` requires refresh_token, uses shared PIN lockout + 10/min limit, revokes all sessions, returns fresh pair (`data.tokens`)
  - [x] Tests: `tests/api/test_credential_change_revocation.py`; SOP: `2026-10-13-revoke-sessions-on-credential-change.md`; FE guide: `fe-integration-guide-credential-change-sessions.md`
  - [x] Mobile sends `refresh_token` and stores `data.tokens` on `/auth/pin/change` (timpbills `eb06db2`, in 1.2.5+8)
  - [ ] Remove the legacy no-`refresh_token` branch of `/pin/change` once app >= 1.2.5+8 is the minimum supported
  - [x] Biometric key revoked on PIN change, both paths (merged with #31's `delete_biometric_key`)

## Phase 2 - Biometric unlock and payments (backend) - released to production 2026-11-18 (PR #31)

Branch `feat/biometric` (62f7d24..HEAD); spec `docs/superpowers/specs/2026-10-13-biometric-unlock-and-payments-design.md`; SOP `2026-10-13-biometric-backend.md`; FE guide `fe-integration-guide-biometric.md` (captured live, 2026-10-13).

- [x] **T1** `biometric_keys` table + `cryptography` dependency
- [x] **T2** Extract shared pin-login helpers and pin-token minter from `PinService`
- [x] **T3** P-256 signature verification core (`biometric_crypto.py`)
- [x] **T4** `BiometricService`: challenge, enroll, unlock, verify (nonce `GETDEL`, canonical key)
- [x] **T5** `/auth/biometric/*` endpoints, kill switch `AUTH_BIOMETRIC_ENABLED`, `/auth/me` fields, shared `pin-login` rate bucket
- [x] **T6** Key revocation on PIN/password/phone change, logout, replay, account deletion + anonymisation
- [x] **T7** Security alert (`NotificationCategory.security`, push always, email if verified)
- [x] **T8** Docs, live-captured FE guide, device simulator, local CI green (1180 passed)
- [x] Open PR to `develop`, merge (PR #31, 2026-10-13), deploy to staging
- [ ] Verify the security alert push and email on a real device/inbox (staging)
- [x] **Mobile (separate repo):** key creation in Secure Enclave/Keystore, enroll flow with PIN, lock-screen auto-prompt, payment approval, revocation handling, Settings toggle (pushed, in 1.2.5+8)
- [ ] Mobile device smoke (real iPhone + Android)
- [ ] Production release (`develop` to `main`) after mobile smoke

## Wallet funding

- [x] Timpbills absorbs Paystack card funding fee; N100 server minimum (2026-09-15, prod)
  - [x] SOP `2026-09-15-absorb-paystack-card-funding-fee.md`; FE guide `fe-integration-guide-wallet-funding.md`

## 🟨 Broadcast, send shortcuts, rewards and app merge (2026-12-14; on staging; production pending)

- [x] Broadcast notifications: backend #185, console #12, app (mobile `main`)
- [ ] Broadcast: email channel (later); check VPS memory for `broadcast-worker` before production
- [x] Send shortcuts: copied number prompt, 26 bank logos, automatic lookup (#186, mobile `main`)
- [ ] Bank suggestion from an account number: built, `bank_suggest_enabled` off until Anchor gives a price and rate limit
- [x] Rewards: admin editable terms, invite milestone bonuses off (N100 per friend) (#188, marketing #19)
- [ ] Rewards: a superadmin can approve their own change; app line "We reverse both rewards" has nothing behind it
- [x] Mobile design branch merged into timpbills `main` (#5, `444ead7`)
- [ ] Newest iOS crash in the live App Store build: cause confirmed (no UIScene); hotfix 1.2.8 (11) ready to archive, timpbills #6 carries it to `main` as 1.2.9 (12); not yet run on iOS 27 or uploaded
- [ ] Anchor cut-over: minimum app build is now 12, not 11 (runbook R1 = 1.2.9)
- [ ] App polish and remaining design screens (polish and the Weysure tile merged in timpbills#7; remaining screens not checked)
- [ ] With Anchor off the app still shows the Cards tab and Home Request button (only if a release with Anchor off is chosen)
- [ ] Before recall is used: `COMPLIANCE_ALERT_EMAIL`, two admins who can decide, terms wording for forced reversal
- [ ] Marketing repo dependency advisories (noticed by a console builder; not triaged)

## Backlog / upcoming

Admin console:
- [ ] Admin action audit trail (a non-tx audit surface; name/email/phone edits
      currently log-only, no persisted row).

Added 2026-12-11 (identified, not started):
- [ ] Production backend release of everything merged since `0b33a6f` (production still on the 2026-11-18 release; develop `6a1dbd38`, alembic head 202612250004), on Adebayo's word; re-ship the marketing admin console with it
- [ ] Business B10 staging proof (see "Business customers framework")
- [ ] AML Tasks 12 to 14 and FE-6 limits (see "AML controls and admin back-office")
- [ ] Scan to pay: mobile scanner, request screen with polling, business settings, reset warnings; marketing `/pay/[code]` landing page and app links (`feature/pay-qr-landing`)
- [ ] Scan to pay later phases: registered businesses (CAC, KYB; AML N21) and NQR interop
- [ ] Savings pockets P6 mobile screens and P7 staging proof
- [ ] Cashback C5 app Earn tab at handoff parity
- [ ] Virtual cards C10 flag on staging, C11 sandbox proof (after Anchor A2)

## Deferred follow-ups

- [x] Gift cards: encrypt delivered items at rest (all kinds) (PR 4 `feature/gift-card-encryption-at-rest`, 2026-12-09; needs `ITEM_ENCRYPTION_KEYS` in staging/prod `.env` before deploy; SOP `docs/sop/2026-12-09-gift-card-encryption-at-rest.md`)
  - [x] Per-provider uniqueness of `webhook_events.provider_event_id` (staging had no duplicates)
  - [ ] Card-funded purchase auto-resume: decided NOT to build (not small; the app can resume client-side); see SOP
  - [ ] Key-rotation re-seal script; FE `unavailable: true` copy; electricity `token` sealing decision
- [x] `_reconcile_bills` `.limit(50)` has no ordering; a large held backlog can starve other rows (fixed: least-recently-requeried first, PR `fix/refund-and-requery-gaps`, SOP `2026-12-09-refund-and-requery-gaps.md`)
- [x] `delivered after tx finalized` and held-tx ERRORs are log lines only; route to an ops alert and admin filter (service `app/services/ops_alerts.py` done; admin console wiring left to the admin plan)
- [x] Requery 4xx still ends in terminal `failed` with no refund after 5 attempts (now held `processing` + ops alert, never failed or refunded; decision in the SOP)
- [x] KycCapExceeded refund bug on legacy (Paystack) wallets (refunds credit with the lock policy)

- [ ] Pre-existing local test drift: `tests/core/test_admin_config_defaults.py`
      and `tests/core/test_config_dojah.py` fail locally on `.env` config
      defaults (unrelated to feature work; confirmed red before the edit-user change).
- [x] CI latent break fixed: pinned `sqlalchemy <2.1` (2.1 defaults `postgresql://` to
      psycopg 3, not installed). Follow-up: commit `poetry.lock` (currently gitignored): decided NOT yet, CI uses Poetry 1.8.4 vs Docker 2.2.1 (PR 6, SOP `docs/sop/2026-12-09-electricity-rows-backfill.md`); steps: bump CI to 2.2.1, commit lock, `poetry check --lock` in CI.
- [x] Old electricity rows: script `scripts/backfill_electricity_rows.py` (dry run default, `--apply`, `--requery`), PR 6 2026-12-09; [ ] run on staging, then prod (needs Adebayo's yes)
- [x] Termii delivery reports (store `message_id`, consume DLR) so `notification_logs.sent` means delivered (PR 3, 2026-12-09; real report shape and signing key still to confirm on staging).
  - [ ] Ask Termii about `C-Alert` route rejections.
- [x] Forgot-password: background send (timing enumeration); `is_phone_verified` checked before SMS; grace-window (soft-deleted) accounts blocked (PR `fix/auth-hardening`, SOP `2026-12-09-auth-hardening.md`)
- [x] Stamp `tokens_revoked_at` in the refresh-token-replay paths (same PR)
- [x] Boot-time "missing key" validation for `TERMII_API_KEY` / `RESEND_API_KEY` (PR 3, 2026-12-09; prod `.env` must have both before release);
      consolidate per-factory `_FAKE_ELIGIBLE_ENVS` onto `app.core.config.FAKE_ELIGIBLE_ENVS`.

Added 2026-12-11 from the 2026-12-09 to 12-11 merges:

AML 6b (PR #145):
- [ ] Mobile reads `available_balance` + `amount_on_hold`
- [x] Task 7 registers hold rules (R04, R07; 2026-12-14, with the Task 7 PR)
- [ ] No auto-expiry on pending holds
- [ ] Paystack bill gate order (Low)

Virtual cards:
- [ ] GET /wallet `available_balance` must subtract unmirrored in-flight outbound (capture 37: shows 9,000, spendable 6,000). Spend paths already enforce
- [ ] C9: inbound credit cap must include card balance (tier cap is wallet + card)

Cashback and Earn:
- [ ] Switch on C4's "Create a savings pocket" Earn task now pockets is merged (product call, needs `POCKETS_ENABLED` on)
- [x] Make EARN_* / REFERRAL_* AppSettings editable from the admin console (EDITABLE_SETTINGS) (done 2026-12-14, #188 and marketing #19; referral on/off and transfer trigger numbers still not editable)
- [ ] (Anchor, Opus) re-check spendable in `_settle_clawback_locked` to close the purchase vs clawback race window (today a mismatch goes to the forced mirror path + ops alert)
- [ ] A clawback that stays short never escalates (hourly warning only); the referral sweep has the same unlimited-retry pattern; the shared Anchor completion debit skips the hold check (pre-existing, all staged debits)

Scan to pay:
- [ ] Postgres test of two concurrent claims, if CI gains a Postgres job
- [ ] Admin UI for the business name history (`qr_business_name_events`); review queue for new names if the block list proves thin

Process (lead):
- [ ] `queue.sh --delete-branch` closed stacked child #167 (GitHub closes PRs whose base branch is deleted). Before deleting a merged branch, retarget its open children to `develop`; retargeting alone does not start CI (close and reopen does)
- [x] PROD admin console login crash (marketing `main` FE-0 to FE-2 needed the backend AML admin API, not yet in production): reverted 2026-12-11 (marketing PR #8); re-ship with the backend production release
- [ ] Marketing `main` auto-deploys production on Vercel; admin console FE work that needs unreleased backend goes to marketing `develop` (staging.timpbills.com) until the backend release

## 🟨 UI redesign backend gaps, account limits (`feature/ui-account-limits`, 2026-12-09; ledger `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`)

- [x] Gap 8: `GET /account/limits` (SOP `docs/sop/2026-12-09-ui-account-limits.md`)
  - [x] Tier, per-transfer and daily limits, usage today, balance max (live from the tier), next tier, tiers table, built on the enforced tables
  - [x] Tests, local captures, FE guide, SOP
  - [x] CI green, merged (#113, 2026-12-09)

## 🟨 UI redesign backend gaps, statements (`feature/ui-statements`, 2026-12-09; ledger `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`)

- [x] Gap 7: account statements as CSV or PDF (SOP `docs/sop/2026-12-09-ui-statements.md`)
  - [x] `GET /statements` month list and `GET /statements/download` (366 day and 5000 row caps, owner only, 10 per hour)
  - [x] Dependency free PDF writer (`app/utils/simple_pdf.py`), CSV with formula injection guard, meta whitelist
  - [x] Tests, local captures, FE guide, SOP
  - [x] CI green, merged (#112, 2026-12-09)

## 🟡 Service logos (2026-12-14, `fix/betting-site-logos`, PR #192)

SOP: `docs/sop/2026-12-14-service-logos.md`.

- [x] `logo_url` on betting providers, served from our own files
- [x] Showmax image in a separate `streaming` list
- [x] Logo files for five betting sites
- [ ] Green CI, merge and staging deploy
- [ ] Logo files for the other nine sites

## 🟨 Bank `logo_url` (`feature/bank-logo-url`, 2026-12-09)

- [x] Logos served from our own files, `logo_url` at read time (SOP `docs/sop/2026-12-09-bank-logo-url.md`)
  - [x] Registry (files named by NIP code, `?v=` content hash), file route with nosniff and sandbox CSP
  - [x] `logo_url` on `GET /transfers/banks` and the resolve bank route; `meta.bank_logo_url` on transactions
  - [x] Tests, local captures, FE guide, SOP
  - [x] CI green, merged (#119, 2026-12-09)
  - [x] Same field on frequent banks (#115)
  - [x] Same field on favourites (#109); recents list people only, so no bank logo there
  - [x] Logo files (`feature/bank-logo-files`, 2026-12-09): official logos from bank sites and Wikimedia, re-encoded 256x256 PNG, `SOURCES.md`
    - [x] 38 files for 27 banks and fintechs (+ wallet and legacy codes); test guards format, size and a source row
    - [x] Captures and FE guide refreshed with the real files
    - [x] CI green, merged (#120)
    - [ ] Union Bank `000018` and Titan Trust `000025` (Union site blocks automated download; Titan Trust merged into Union)

## ✅ Own bank code setting (`fix/own-bank-code-setting`, 2026-12-09)

- [x] `ANCHOR_OWN_BANK_CODE` replaces the Providus constant in the free route and the NIP guard (SOP `docs/sop/2026-12-09-own-bank-code-setting.md`)
  - [x] Required outside dev/test (boot refuses), six digits; row-stored bank code also counts as ours
  - [x] Tests, SOP; codes from Anchor's bank list: staging `000023` (Providus), production `120001` (9PSB)
  - [x] Env values in the encrypted env files (lead, #116), merged before this PR
  - [x] Opus review (HIGH + 2 MEDIUM + LOW fixed)
  - [x] CI green, merged (#117, 19933a6, live on staging 2026-12-09)
  - [x] #109 favourites purge switched to the setting (pushed to #109)

## 🟨 UI redesign backend gaps, frequent banks (`feature/ui-frequent-banks`, 2026-12-09; ledger `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`)

- [ ] Gap 3: `GET /transfers/banks/frequent` from the user's own bank transfers (SOP `docs/sop/2026-12-09-ui-frequent-banks.md`)
  - [x] Route, service, tests, local captures, FE guide, SOP
  - [x] CI green, merged (#115, 2026-12-10)
- [ ] Gap 4 (bank health) deliberately not built: no real per-bank measure; needs a product decision

## 🟨 UI redesign backend gaps, account bank intro fields (`feature/ui-account-bank-fields`, 2026-12-09; ledger `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`)

- [ ] Gaps 11 and 12: partner `bank_name` before the account exists; `resend_available_in` on phone start (SOP `docs/sop/2026-12-09-ui-account-bank-fields.md`)
  - [x] Both fields, `ANCHOR_PARTNER_BANK_NAME` setting, tests, local captures, FE guide, SOP
  - [x] Wording confirmed: staging `Providus Bank`, production `9PSB` (env values in PR #116)
  - [x] CI green, merged (#114, 2026-12-10, `f9f2041`)

## 🟨 Help centre content, UI gap 17 (`feature/help-content`, 2026-12-09; ledger `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`)

- [ ] `GET /help`: FAQ, categories and support contacts from `app/content/help.json` (SOP `docs/sop/2026-12-09-help-content.md`, FE guide `docs/fe-integration-guide-help-content.md`)
  - [x] Strict schema, shipped-file test in CI, ETag 304, public with per-IP limit
  - [x] Contacts from published values; FAQ list empty until wording is approved
  - [x] Tests, local captures, FE guide, SOP
  - [x] CI green, merged (#126, 2026-12-10, `c38de1a`)
  - [ ] FAQ wording from Adebayo; support hours (parked by Adebayo 2026-12-10)

## 🟨 BVN-locked profile fields, UI gap 19 (`feature/identity-lock`, 2026-12-09; Adebayo: "Lock it (A)")

- [ ] Name and BVN gender fixed after BVN verification (SOP `docs/sop/2026-12-09-identity-lock.md`, FE guide `docs/fe-integration-guide-identity-lock.md`)
  - [x] Rule module: verified = tier 2+; full_name locked; gender locked when the BVN gave one; DOB rule unchanged; address editable
  - [x] `identity {verified, source, legal_name, locked_fields}` on `/auth/me` and `PATCH /auth/me`
  - [x] 409 `FULL_NAME_LOCKED`, `GENDER_LOCKED`, `DATE_OF_BIRTH_LOCKED`; whole request refused
  - [x] A BVN pass copies the BVN name and gender into the profile
  - [x] Counts-only report `scripts/report_identity_name_mismatch.py`
  - [x] Tests, local captures, FE guide, SOP
  - [x] CI green, merged (#127, 2026-12-10, `07f4c59`)
  - [x] Staging counts (2026-12-10): 4 verified, 1 name differs, 3 with no BVN name stored, 0 gender differs
  - [x] Clean-up script `scripts/backfill_identity_name.py`, dry run by default (PR #132, merged 2026-12-10, `7c8ad6d`)
  - [x] Applied on staging with Adebayo's word ("Yes, on staging", 2026-12-10): 1 name set, 1 inbox note, 0 failed; rerun finds nothing
  - [ ] Production counts, and Adebayo's word before any production run

## ✅ anchor_accounts account number index and uniqueness (`fix/anchor-accounts-bank-number-unique`, 2026-12-09)

- [x] Migration `202612180003`: index on `account_number`, partial unique `(bank_code, account_number)` and unique number with no stored bank (SOP `docs/sop/2026-12-09-anchor-account-number-unique.md`)
  - [x] Model indexes, duplicate guard, tests; Postgres round trip and guard proved on a scratch DB
  - [x] Re-chained onto the develop head at merge time, CI green, merged (#118, 2026-12-10, `dafbf15`)

## 🟨 Notifications inbox, UI gap 16 (`feature/notifications-inbox`, 2026-12-09; ledger `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`)

- [x] In-app inbox from the push copy (SOP `docs/sop/2026-12-09-notifications-inbox.md`, FE guide `docs/fe-integration-guide-notifications-inbox.md`)
  - [x] `notifications` table, migration `202612180004`
  - [x] Written by `NotificationService.dispatch`, best effort, regardless of push preferences
  - [x] `GET /notifications` (keyset cursor), `GET /notifications/unread-count`, `POST /notifications/{id}/read`, `POST /notifications/read-all`
  - [x] Deleted accounts' rows purged by the anonymisation job
  - [x] Tests, local captures, FE guide, SOP
  - [x] CI green, merged (#124, 2026-12-10, `b6d8421`)
  - [ ] Retention job (follow-up)

## 🟨 UI redesign backend gaps, recents and favourites (`feature/ui-recents-favourites`, 2026-12-09; ledger `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`)

- [x] Gap 1 and 2: recent Timpbills recipients and favourites (SOP `docs/sop/2026-12-09-ui-recents-favourites.md`)
  - [x] `GET /transfers/p2p/recents`, derived from the caller's own p2p history, masked phone, `recipient_ref` reuse
  - [x] `/favourites` list, add (timpbills, bank typed, bank from resolve), delete, cap 50, idempotent
  - [x] `favourites` table and migration `202612180001`; anonymisation purge
  - [x] Anonymisation purge follows the own bank code (row's stored code, else `ANCHOR_OWN_BANK_CODE`), not Providus
  - [x] `logo_url` on every favourite (bank: hosted logo or null; timpbills: null); recents list people only, so no bank logo there
  - [x] Tests, local captures, FE guide, SOP
  - [x] CI green, merged (#109, 2026-12-10, `30494ad`)
  - [ ] Privacy review recorded

## ✅ UI redesign backend gaps, spend summary (`feature/ui-spend-summary`, 2026-12-09; ledger `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`)

- [x] Gap 6 and the stored part of gap 5: spend summary and transfer category (SOP `docs/sop/2026-12-09-ui-spend-summary.md`)
  - [x] `GET /transactions/summary` over the whole range, Lagos days, 93 day cap, zero-filled days, by_category
  - [x] `transactions.category` + migration `202612180002`; `category` on send bodies and transaction views
  - [x] Tests, local captures, FE guide, SOP
  - [x] CI green, merged (#110, 2026-12-10, `cae4cdf`)

## 🟨 Tier limits of 2026-12-09 (`feature/tier-limits-2026-12`; Adebayo: t0/1 50k a day and 200k max, t2 200k/500k, t3 5m/unlimited)

- [x] New tier table enforced (SOP `docs/sop/2026-12-09-tier-limits.md`, FE guide `docs/fe-integration-guide-ui-account-limits.md`)
  - [x] Outbound limits: t0/1 50k per transfer and 50k a day; t2 and t3 unchanged
  - [x] Settings split `*_tier0_2` into `*_tier0_1` and `*_tier2`; migration 202612180005 moves stored rows (round trip on scratch PG)
  - [x] Balance caps t0 = t1 = 200k; card funding pre-check, `GET /wallet` and admin detail read the live tier cap
  - [x] `/account/limits` follows approved setting changes
  - [x] Over-cap bank credits: existing LOCK behaviour pinned by tests
  - [x] Decision (a), Adebayo 2026-12-09: over the cap stays spend-locked until tier 2; lock state, 423 and the required Upgrade UX captured live and written into the FE guide and SOP
  - [x] Counts-only report `scripts/report_tier_cap_exposure.py`
  - [x] Tests, captures re-run, FE guide, SOP
  - [x] CI green, merged (#130, 2026-12-10, `23c63c7`)
  - [x] Staging counts (2026-12-10): 3 tier 1 wallets, none above 200k; no tier 0 above 200k
  - [ ] Production counts; any notice to tier 1 users above 200k (lead)

## No Paystack money in once Anchor is on (2026-12-17)

- [x] Card top up and Paystack virtual account refused. SOP `2026-12-17-no-paystack-for-anchor-users.md`
- [ ] Release to production
- [ ] Close issued Paystack virtual accounts (runbook step 8)

## Anchor account number alert (2026-12-24)

- [x] ERROR `anchor_number_stuck` plus ops email when a row waits over an hour in `number_pending` (once an hour per row, Redis first sighting). SOP `2026-12-24-anchor-number-pending-alert.md`. PR #227, released in #228 (2026-12-25)
- [x] `OPS_ALERT_EMAIL` (two addresses) added to the staging and production encrypted env files (2026-12-24, in PR 225); [ ] live on production only after the next release; [ ] `SENTRY_DSN` still unset (needs a Sentry project)
- [ ] Anchor issues the account number for the staff account (Anchor's side; asked 2026-12-24)
- [ ] Capture a live `accountNumber.created` webhook (handler exists, never fired live; check it finds the account); ask Anchor whether live 9PSB accounts use deposit account numbers or `ReservedAccount`

## Anchor BVN phone without a code (2026-12-24)

- [x] Send Anchor the BVN's own phone instead of asking the user for a code (backend only). SOP `2026-12-24-anchor-bvn-phone-no-otp.md`. PR #227, released in #228 (2026-12-25)
- [x] Released to production 2026-12-25 (PR #228, `9a3834d6`, deploy green, health 200)
- [ ] First mismatched BVN phone on production: third user `7013b34a` was REJECTED by Anchor (BVN item rejected, no reason); phone and name at Anchor match. Needs Anchor's reason or a retry with a customer created with the BVN phone
- [x] Second staff user `6a573b31`: linked by one-off script to their 1 Dec hand made customer (BVN was in use there), original email restored, account `active` with number 2026-12-25
- [x] Account numbers arrive automatically for accounts our code opens (4 seconds, live 2026-12-25)

