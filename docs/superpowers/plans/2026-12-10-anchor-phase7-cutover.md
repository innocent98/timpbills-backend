# Anchor BaaS Phase 7: migration off Paystack and production cut-over (Implementation Plan)

> **APPROVED 2026-12-08 22:39 WAT** by Adebayo ("Approve with defaults"): N1-N12 = the recommended defaults, L1-L22 and lead review R1-R3 accepted.

> **STATUS: DRAFT, to approve.** L1 to L22 are the lead's calls. N1 to N12 need Adebayo. None of N1 to N12 blocks the build Tasks 1 to 10; they gate the production stages (Tasks 14 to 17).

## Open questions for Adebayo (short list; full wording in the N table)

1. **N1** How long do the old Paystack account numbers keep working? (Default: 30 days from the public switch.)
2. **N2** Which accounts are on the staff list in production? (Default: yours plus one other trusted person with their own BVN.)
3. **N3** The real money for the live tests. (Default: about ₦20,500 in total, almost all of it comes back to you.)
4. **N4** How much money goes into the Anchor Master account before the switch? (Default: every customer balance being moved, plus ₦100,000 spare.)
5. **N5** May we run one read-only count on the production database? (Default: yes, counts and totals only, no names.)
6. **N6** Existing verified users: type the BVN again, no new selfie? (Default: yes, as the design says.)
7. **N7** Customers with money but no BVN who never verify. (Default: money stays safe and frozen; on request, support pays it to their own bank after an ID check.)
8. **N8** When and how often we message customers. (Default: one notice at the switch, one reminder 7 days before the old numbers stop.)
9. **N9** The switch date. (Default: none until every gate in Task 16 is green.)
10. **N10** Old app versions: block everything, or only payments? (Default: only money screens; browsing still works.)
11. **N11** What happens to the Paystack account after the window. (Default: turn off the old numbers on the last day; keep the Paystack account open 90 more days for card refunds and disputes.)
12. **N12** Your tasks with Anchor before the switch. (Default: you ask Anchor for the ₦5M limits and whether tier 2 accounts have a maximum balance.)

---

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every Timpbills customer ends up on Anchor. Users who have a BVN get an Anchor account and their current balance is moved into it by a free book transfer from Master. Users without a BVN keep their balance frozen until they verify. Old Paystack account numbers keep crediting for a transition window, and each late credit lands in the user's Anchor account through Master. Customers are told their new account number by push and email. The card top-up rail and PendingBillIntent are retired, and old app builds are forced to update. Production goes live in two steps: first a **staff allow-list** (only listed user ids can touch Anchor flows) for a live proof with real money, then the public switch.

**Architecture (three new pieces, everything else reused):**
1. **Rollout gate** `app/services/anchor_rollout.py`: one function `anchor_enabled_for(db, user)` replaces every *user-facing* `settings.ANCHOR_ENABLED` check. It reads two app settings: `anchor_rollout` (`off` / `staff` / `public`, fail closed to `staff` when absent) and `anchor_staff_user_ids`. Background workers (webhooks, sweeps, reconciler) keep the global `ANCHOR_ENABLED`, so money that already sits at Anchor always settles.
2. **Wallet migration** `app/services/wallet_migration_service.py`: in ONE commit under the user's money lock and the wallet row lock, it snapshots the balance, spend-locks the wallet with a new reason `migrating`, flips `wallets.provider` to `anchor` and stages a phase 4 credit outbox row (new `BookPurpose.migration`, Master to user). When Anchor confirms, the mirror is **not** credited again (it already holds the balance); the lock clears and the user is notified. A dry-run-first script drives it in batches.
3. **DVA forwarding:** a `dedicated_nuban` credit for a wallet whose provider is `anchor` becomes a `wallet_funding` tx in `processing` plus a staged Master to user credit (new `BookPurpose.dva_forward`); the mirror is credited only when Anchor confirms (phase 4 L7 pattern).

Plus a **minimum app version gate** (header `X-App-Version`, settings `min_app_build_ios` / `min_app_build_android`, 426 `APP_UPDATE_REQUIRED`), and the card rail retired by the same public switch, with code deletion in a cleanup PR after the window closes.

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Celery beat, Redis locks, `app/integrations/anchor/`, `app/integrations/paystack/`, pytest (SQLite unit + one new Postgres-only concurrency module). Flutter: Riverpod, freezed, Dio, go_router, design-system components.

**Spec:** `/Users/adebayovictor/Documents/mobile/timp/docs/specs/2026-12-01-anchor-baas-design.md` sections 3 (D3, D4, D11), 5.8 (migration), 5.10 (Master float), 5.11 (old app versions), 8, 10 (phase 7), 12, 14 (no-BVN balances frozen; 30-day window proposed, unconfirmed). Inputs:
- Phase 4 plan `docs/superpowers/plans/2026-12-04-anchor-phase4-money-out.md` **L3 = option A** (Adebayo 2026-12-03): from cut-over a user needs BVN and an Anchor account to pay for anything; no-BVN users browse only; card rail and PendingBillIntent deleted then. L2: card top-up already 409 for `anchor` wallets. L16: production gate list (carried here).
- Phase 6 plan `docs/superpowers/plans/2026-12-09-anchor-phase6-bank-out.md` **R2**: the staff allow-list and the live bank proof (old Task 12, N4, N6, N7, R5-p6) moved into this phase.
- Phase 3 checklist gate (#68 Opus I3): written confirmation from Anchor that one transfer never appears as both an InboundNIPTransfer and a Payment.
- Spec 5.9 (card top-ups booked from Master) is **superseded** by phase 4 L2 and L3 = A.

## How we work (rules for every task and every sub-agent brief)

- **No AI attribution anywhere** in git or GitHub: no Co-Authored-By, no session lines or links, no "Generated with" footers, in commits, PR bodies, comments or review replies.
- **No `claude/` branches.** Build branches off `origin/develop` (`ec50de7` or newer), worktrees under `timp/.worktrees/`:
  - PR A `feature/anchor-phase7-rollout-gate` (Tasks 1 to 3).
  - PR B `feature/anchor-phase7-migration` (Tasks 4 to 9), stacked on PR A only if Task 4 needs Task 1's helper; otherwise off develop.
  - PR C `chore/anchor-phase7-retire-card-rail` (Task 17, after the window closes).
  - Plan branch `docs/anchor-phase7-plan`. First commit on each build branch is this plan.
- **Local checks only:** `poetry run ruff check` on touched files and only the touched test files (`.venv/bin/pytest <files> --no-cov -q` with the CI env block). Never the full suite, a shard, e2e, coverage or image scans locally. CI decides format and mypy. A run not finished in a few minutes is killed and left to CI. One heavy job at a time. Mobile: `flutter analyze` plus the touched test files only.
- Alembic: one head, then upgrade, downgrade and upgrade on a scratch Postgres container, then remove the container.
- **Backend PRs go to `develop`**, then develop to main for prod. **Mobile commits go to `main`** in `timp/timpbills`, after the backend PR is open. Pull first. Never commit, stash or reset the unrelated `*.g.dart` churn.
- **Merge only on Adebayo's own word** ("merge #N"). Nobody else merges. **Nothing in production changes** (env, app settings, scripts with `--apply`, webhooks, deploys) without his explicit go for that step.
- **Device smoke = our one iOS simulator pass against staging.** Never the Android emulator.
- **Never print, log, store in Sentry or return secrets or PII:** BVN, account numbers, names, phone numbers, emails, narrations, Anchor or Paystack bodies, API keys. Scripts print counts and kobo totals only, never ids or names (phase 3 `backfill_wallet_provider.py` style).
- Amounts: Anchor integer kobo through `_kobo`, `Decimal` only, never floats.
- Copy: design-system components only, full-width bottom sheets, label-left and value-right rows, **no em or en dashes** in any user-facing copy, push, email or new error message.
- Docs per stage: SOP `docs/sop/2026-12-XX-anchor-phase7-cutover.md`, ticks in `docs/checklist/master-build-checklist.md` (new phase 7 section), FE guide `docs/fe-integration-guide-anchor-migration.md` **from live staging captures only**, with gaps labelled inline, runbook `docs/deployment/anchor-cutover-runbook.md`, and the iOS simulator pass vs staging.
- Reviews: Sonnet implements and runs per-task reviews. **Opus per task for Tasks 1, 3, 5, 6 and 9** (auth boundary, BVN, money movement, concurrency). One Opus whole-diff review per PR. At most 2 to 3 agents at once.

## Decisions already taken (not reopened)

| Item | Answer | Source |
|---|---|---|
| Who moves | Every user. BVN users get an Anchor account; balance moved by book transfer from Master. | Spec D3, 5.8 |
| No-BVN users | Browse only from cut-over. A balance they hold is frozen with a clear message until they finish BVN, then it moves. | Phase 4 L3 = A; spec 14 |
| Card rail | No card top-up on Anchor. Card rail and PendingBillIntent deleted after cut-over. | Phase 4 L2, L3 |
| Old Paystack numbers | Keep crediting for a transition window; a credit for a migrated user lands via Master to user book transfer. | Spec 5.8 |
| Notices | Push + email with the new account number, once per user. | Spec 5.8, 8 |
| Old apps | Minimum app version; cut-over waits until the new app is in both stores. | Spec 5.11 |
| Existing verified users | Re-enter BVN once, checked against the stored last 2 digits, no new selfie. | Spec 5.8 |
| Webhooks | Pointers only; always fetch from Anchor; webhook is the source of truth over verify-on-return. | Spec 5.7 |
| Bank-out in prod | Opens separately by `anchor_bank_out_enabled`, only after the live ₦10,000 transfer. | Phase 6 |

## Needs Adebayo (plain language)

| # | Question | Options | Recommended default |
|---|---|---|---|
| N1 | **How long do the old Paystack account numbers keep working** after the switch? | (a) 30 days. (b) 60 days. (c) Until almost nobody uses them. | **(a) 30 days.** Money sent to an old number during that time still reaches the customer's new account. On the last day we turn the old numbers off. A reminder goes out 7 days before (N8). |
| N2 | **Which production accounts are on the staff list** for the live tests? | Any user accounts you name. | **Yours, plus one other trusted person who has their own BVN** (each BVN can open only one account, and the person to person test needs two people). |
| N3 | **Real money for the live tests.** | The amounts below, from your own bank and your staff accounts. | **About ₦20,500 moves, and almost all of it comes back to you:** ₦10,000 sent in from your bank; a ₦100 airtime purchase plus one forced refund; ₦100 between the two staff accounts; ₦100 then ₦10,000 sent out to your own bank. Real costs: the ₦50 stamp duty, any ₦50 Anchor transfer fees, and the ₦100 airtime. |
| N4 | **How much to put in the Anchor Master account before the switch.** | (a) Exactly what customers hold. (b) That plus a spare amount. | **(b): every balance being moved (from the count in N5) plus ₦100,000 spare** for refunds, late transfers to old numbers and Anchor fees. Alert when Master drops below ₦50,000. You move this from the company bank, which receives the Paystack payouts. |
| N5 | **May we run one read-only count on the production database?** | Yes / no. | **Yes.** It tells us how many customers and how much money must move, with no names or numbers printed. We cannot size the Master top-up without it. |
| N6 | **Existing verified customers:** how do we confirm the BVN they type again is theirs? | (a) As designed: no new selfie; the last 2 digits and the birth date we already hold must match, and Anchor checks it too. (b) Also pay Dojah for a quick BVN check (no selfie). (c) Make them redo the full selfie. | **(a).** Guessing another person's BVN with the same last 2 digits and the same birth date is not realistic, and it costs nothing. (c) adds a cost per customer and drops some of them. |
| N7 | **Customers with money but no BVN who never verify.** | (a) Keep it frozen forever. (b) Keep it frozen; on request, support pays it to the customer's own bank after an ID check. (c) Pay everyone out automatically. | **(b).** The money is safe and theirs. A monthly reminder goes out while it is frozen. We build no new screen for this; support uses an ops script. |
| N8 | **When and how often we message customers.** | Number of messages and timing. | **Three kinds, each sent once** (plus, per lead review R2-p7, a monthly reminder only to customers whose balance is frozen, stopping once they verify): (1) at the switch, "your account is moving" (or "verify your BVN to keep using your balance" for customers without BVN); (2) when the move finishes, "your new account number"; (3) 7 days before the old numbers stop, a reminder. |
| N9 | **The switch date.** | Any date you pick. | **No date until every gate in Task 16 is green**, then a weekday morning (Lagos time) when you and the lead are both available for the day. Not a Friday. |
| N10 | **Old app versions after the switch.** | (a) Block only the money screens with "Please update Timpbills to continue." (b) Block the whole app. | **(a).** People can still log in and look; anything that moves money asks them to update. |
| N11 | **The Paystack account after the window.** | (a) Turn off the old numbers on the last day and keep the Paystack account 90 more days. (b) Close it at once. | **(a).** Card refunds and disputes from before the switch can still arrive for a while. |
| N12 | **Your tasks with Anchor before the switch.** | Done by you. | **(1)** Ask Anchor to raise customer limits to ₦5M (tier 3). **(2)** (Removed by lead review R1-p7: we settle the double-credit question ourselves.) **(3)** Live API key and live webhook secret into the production env file (you edit it). **(4)** Confirm whether Anchor caps how much a tier 2 account may hold (if yes, big balances may not move in one go). |

## Lead's calls in this plan (to approve)

| # | Call | Why |
|---|---|---|
| L1 | **Rollout gate.** New `app/services/anchor_rollout.py` with `rollout_mode(db) -> off/staff/public` and `anchor_enabled_for(db, user) -> bool` = `settings.ANCHOR_ENABLED` AND (`public`, or `staff` and `str(user.id)` in `anchor_staff_user_ids`). App setting `anchor_rollout` **fails closed to `staff`** when absent; `anchor_staff_user_ids` is a comma list of UUIDs (absent = empty). Both are DB rows: no deploy, no env change. | Prod has no staff-only switch today: `ANCHOR_ENABLED` is all or nothing (phase 6 R2). Fail closed means a prod deploy with the env flag on exposes Anchor to nobody until the row says otherwise. |
| L2 | **What the gate covers (user-facing, per request):** `anchor_account.py` (`_require_enabled`, `_bvn_step_available`, `_body`), `kyc.py:83` (`/kyc/config.anchor_enabled` becomes per user), `kyc_service.py:176` (profile collection and BVN retention) and `:420`, `:490` (enqueue of `open_anchor_account` after BVN pass), `transfers.py:115` and every transfers route, `bank_out_gate.guard_bank_out`, `AnchorMoneyService.guard_enabled` / `guard_p2p_enabled` (gain a `user` argument), `wallet.py` flags. **P2P requires both sender and recipient to pass the gate** (staff to staff only in staff mode). **Not gated (global `ANCHOR_ENABLED` only):** `/webhooks/anchor`, every Celery task in `anchor_tasks.py`, the reconciler, `account_tasks._freeze_anchor_accounts`, refunds and credits already staged. | A user outside the list must see exactly today's Paystack app. Money already at Anchor must always settle, whatever the gate says. |
| L3 | **Staging keeps working:** before PR A merges, the lead inserts `anchor_rollout = public` on staging by SQL (the table exists; old code ignores the row). Prod gets `anchor_rollout = staff` and the N2 ids before `ANCHOR_ENABLED` is turned on there. | No window where staging goes dark; prod never opens by accident. |
| L4 | **Minimum app version.** Mobile R1 sends `X-App-Version: <version>+<build>` and `X-App-Platform: ios/android` on every request. New dependency `require_supported_app` in `app/api/deps.py`: when `min_app_build_<platform>` (app setting, int, default 0 = off) is above the build in the header, or the header is **missing** (every store build today sends none; confirmed: no version header in `lib/core/network/`), it returns 426 `APP_UPDATE_REQUIRED` "Please update Timpbills to continue." Applied to money and account routes only (N10): `POST /wallet/fund`, bill purchase routes, gift card purchase, intl airtime, education, all `/transfers/*`, `/anchor/account*`, `POST /kyc/verify/start`. Not applied to auth, profile, catalog, history, admin, webhooks. Requests with no header and no platform use the higher of the two minimums. | Old builds (≤ 1.2.7+10, assumption: what is in the stores) offer card top-up and have no Anchor screens. They cannot render a new "update" screen, but `ApiException` already carries the server `message` (`lib/core/network/api_exception.dart`); whether every old error view shows it is an **assumption** checked in Task 12. |
| L5 | **Existing verified users (tier 2 and 3) activate without a selfie.** New `POST /api/v1/anchor/account/activate` `{bvn, gender?, address?}` (PIN not needed; full auth gates; `5/minute`; idempotent while a row exists). Checks in order: gate (L1); `kyc_level` is tier 2 or 3; no `user.bvn_bidx` yet; the latest passed BVN `KycRecord.masked_id` last 2 digits equal the typed BVN's; `user.date_of_birth` present; blind index not held by another user (`bvn_in_use`, phase 2 L4). Then store `bvn_ciphertext` / `bvn_bidx` (phase 2 path), collect gender and address if missing (phase 2 L2), enqueue `open_anchor_account`. Anchor's TIER_2 check runs on BVN + DOB + gender. Errors: 422 `BVN_MISMATCH` "This BVN does not match the one you verified with.", 409 `BVN_IN_USE` (phase 2 copy), 409 `ALREADY_ACTIVATED`. Attempt counter: 5 wrong BVNs per day then 429. `GET /anchor/account` gains `activation_available`. | Spec 5.8. Today `_bvn_step_available` only allows tier 1, so tier 2 and 3 users have **no path** to Anchor (confirmed in `anchor_account.py`). N6 for the stronger options. |
| L6 | **Migration bookkeeping.** New table `anchor_wallet_migrations`: `id`, `user_id` unique, `amount_kobo` (snapshot, ≥ 0), `book_transfer_id` FK null (null for zero balances), `status` (`staged`, `completed`), `notified_at`, `created_at`, `completed_at`. New `BookPurpose.migration` and `BookPurpose.dva_forward`. New `SpendLockReason.migrating`. **No transaction row** for the move: the customer's balance does not change, so a history line would read as new money. Admin sees the migration row. | One row per user makes the script resumable and idempotent (unique `user_id`). The outbox row is the phase 4 credit machinery, unchanged except L8. |
| L7 | **Migrate one user, one commit,** `WalletMigrationService.migrate(user_id)` under `anchor:money:<user>` and `Wallet FOR UPDATE` (with `populate_existing`): require `AnchorAccount.status == active` and `wallet.provider == paystack` (else no-op with a reason); no in-flight Paystack work for the user (a `pending`/`processing` bill, card funding or DVA tx; else skip, retried next batch). Snapshot `balance`. If 0: flip provider, migration row `completed`, done. Else: flip provider, `spend_locked = true` with reason `migrating`, `stage_credit(purpose=migration, amount=balance)`, migration row `staged`, all in one commit; `after_commit` sends it (phase 4 L7). | Flipping in the same commit means every later credit (late DVA money, refunds of old purchases) already takes the Anchor path, so there is no window where money lands on the wrong rail. The reconciler skips the user while the row is in flight (phase 4 L13). |
| L8 | **Settling a migration credit** (in `_finish_credit`, purpose `migration`): on `COMPLETED`, write the `Payment(provider="anchor")` audit link and key `anchor_bk:<id>`, **do not change `wallets.balance`**, clear the spend lock **only if** its reason is `migrating`, migration row `completed`, then notify (L13). Failed attempts retry forever with new references (phase 4 L8); ERROR `anchor_migration_stuck` on the 5th failure. Master short is a normal retry (ops funds Master). | The mirror already holds the money; crediting it again would double the balance. The lock stops spending money Anchor does not hold yet. |
| L9 | **Over-cap lock is not cleared by a KYC upgrade when the reason is `migrating`.** The tier-upgrade path that clears `over_cap` locks gets a reason check. | Otherwise a tier 3 upgrade mid-move would let a user spend money not yet at Anchor. |
| L10 | **Auto-migrate on activation.** When `AnchorAccountService.advance` reaches `active`, `flip_wallet_provider` is replaced by `WalletMigrationService.migrate` in the same flow (after the status commit, via Celery). The old "only when balance is 0 and no live DVA" guard goes away: phase 7 handles both. The batch script covers everyone already `active`. | One path for new signups, existing users activating, and the batch. |
| L11 | **Late Paystack DVA credit for an `anchor` wallet** (`webhooks.py` `dedicated_nuban` branch and `reconcile_dva_funding`): create the `wallet_funding` tx (`funding_channel: "dedicated_nuban"`, `forwarded_to_anchor: true`) in `processing`, `stage_credit(purpose=dva_forward)`, commit. On `COMPLETED`: mirror credit (`OverCapPolicy.LOCK`, key `anchor_bk:<id>`), tx `success`, the existing `wallet_funded` push. Same Paystack event dedupe as today. `paystack` wallets keep today's code unchanged. | Spec 5.8. The money did land in our Paystack balance, so it must reach the customer; the mirror moves only when Anchor holds it. |
| L12 | **Frozen Paystack wallets after the public switch.** When `rollout_mode == public`, a wallet still on `paystack` cannot spend: purchases, gift cards and transfers return 403 `BVN_REQUIRED` "Verify your BVN to use your balance. Your money is safe." Credits (DVA, refunds) still land. `GET /wallet` gains `frozen_until_bvn: true`. In `staff` mode public users keep today's Paystack app in full (card top-up included). | Phase 4 L3 = A and spec 14. One switch, so staff mode changes nothing for the public. |
| L13 | **Card rail retired by the same public switch:** `POST /wallet/fund` returns 410 `CARD_FUNDING_RETIRED` "Card top up is no longer available. Add money by bank transfer." and `card_funding_enabled` is false for everyone. The Paystack `charge.success` card branch stays (a checkout opened before the switch still closes, flagged for ops by `card_funding_guard`, as today for anchor wallets). The code is deleted in PR C after the window. | The app already hides card options from `card_funding_enabled` (`payment_method_sheet.dart:137`, cable, data, education pages), so R1 needs no card code change to go dark. |
| L14 | **Notifications.** New events: `anchor_account_moved` (after L8 completes, or at once for zero balances; title "Your new Timpbills account", body with bank and account number; push + email; once, `notified_at`), `anchor_bvn_needed` (switch notice to users with a frozen balance or a live DVA, no BVN), `dva_retiring_reminder` (7 days before the window ends, to users whose DVA got a credit in the last 90 days or who still hold a DVA). Category: the one users cannot switch off (assumption: a security or account category exists; Task 8 confirms, else a new `account_notices`). Sent by `scripts/send_anchor_notices.py <kind> [--apply] [--batch N]`, dry run by default, 200 per batch with a pause. | Spec 8. Once per user is enforced in the DB, so a rerun of the script never spams. |
| L15 | **Migration script** `scripts/migrate_wallets_to_anchor.py [--apply] [--batch 100] [--user-id X] [--max-total-kobo N]`: dry run by default, prints counts and kobo totals (eligible, zero balance, skipped in flight, skipped not active, already done, Master needed vs Master available). `--apply` refuses if Master available is below the batch total plus the N4 floor. Resumable (unique `user_id`). Runs inside the api container like `anchor_link_staging_user.py`. | Dry run first, money-safe, restartable after any crash. One book transfer per user (not Anchor bulk): the outbox already makes each idempotent; bulk saves nothing at our scale. |
| L16 | **DVA deactivation** at window end: new Paystack client call `deactivate_dedicated_account(id)` (assumption: Paystack's `DELETE /dedicated_account/{id}`; Task 0 confirms from docs) and `scripts/deactivate_paystack_dvas.py [--apply]`, which sets `VirtualAccount.status = deactivated`. A credit that still arrives later is still forwarded (L11). | N1, N11. |
| L17 | **Payout of a frozen balance on request** (N7): `scripts/ops_payout_frozen_balance.py <user-id> --bank-code --account-number [--apply]` from Master by NIP through the phase 6 send core, as a `bank_transfer` tx tagged `ops_payout`, after support's ID check. Dry run by default. | No new screen. Built only if N7 = (b). |
| L18 | **Postgres two-session concurrency tests** (new module `tests/pg/`, marker `pg`, skipped unless `DATABASE_URL` is Postgres; CI's existing Postgres service runs them). Unit tests run on SQLite, which has no `FOR UPDATE`, so the row locks have never been proven. Cases in Task 9. | Phase 6 Review Focus asks for it; prod gate. |
| L19 | **Reconciler additions:** skip a user while their migration row is `staged` (already covered by the in-flight outbox skip; pinned by test). New daily summary log `anchor_migration_summary` (counts and kobo: paystack wallets left, frozen total, staged total, forwarded today). New ERROR `paystack_liability_nonzero` once a day after the window if any `paystack` wallet holds money (expected for N7 users; info, not drift). | Ops can see the Paystack side going to zero. |
| L20 | **Admin:** user page shows `migration {status, amount, completed_at}`; `GET /admin/anchor/migrations?status=` lists them (ids, kobo, age, no names). | Ops can answer "where is my money". |
| L21 | **Bank-out stays separate:** `anchor_bank_out_enabled` stays false in prod until live proof step 6 passes; turned on for the public after the switch is stable (day 1 at the earliest). | Phase 6 rollback model unchanged. |
| L22 | **Live NIP return payload:** if any live outbound transfer fails after pending or is reversed during the live proof or the first week, its payload is scrubbed into captures and checked against the phase 6 `anchor_nip_return_ignored` guard. Nobody forces a reversal on purpose. | Phase 6 R5-p6. |

### Lead review (lead 10, 2026-12-08)
| # | Amendment | Why |
|---|---|---|
| R1-p7 | N12 item (2) dropped: we do not ask Anchor whether one inbound transfer can arrive as both an InboundNIPTransfer and a Payment. The live ₦10k inbound (Task 15) and the `anchor_drift_overcredit` alarm settle it. | Spec D11 and Adebayo's standing rule (2026-12-01/03): unknowns are settled by our own evidence, not Anchor questions. |
| R2-p7 | N8 lists the frozen-balance monthly reminder (from N7) as a fourth message kind, so "each sent once" is not contradicted. | Consistency between N7 and N8. |
| R3-p7 | Accepted as drafted: L1 fails closed to `staff`, L2 P2P needs both sides on the list, L7/L8 never touch the mirror for a migration, L18 Postgres race tests are a prod gate. | These carry the money risk; reviewed against phase 4 L7/L8/L13. |

### Exact user-facing copy (no dashes)

| Where | Text |
|---|---|
| 426 `APP_UPDATE_REQUIRED` | "Please update Timpbills to continue." |
| Update screen (R1) | title "Update Timpbills", body "A new version is ready. Update to keep paying bills and sending money.", button "Update now" |
| 403 `BVN_REQUIRED` | "Verify your BVN to use your balance. Your money is safe." |
| 410 `CARD_FUNDING_RETIRED` | "Card top up is no longer available. Add money by bank transfer." |
| 422 `BVN_MISMATCH` | "This BVN does not match the one you verified with." |
| 409 `ALREADY_ACTIVATED` | "Your account is already active." |
| Home banner, existing verified user | "Get your new Timpbills account. It takes one minute." button "Get my account" |
| Activation screen | title "Confirm your BVN", body "Enter your BVN once more to open your account. No selfie needed." |
| Balance moving (spend-locked `migrating`) | "We are moving your balance to your new account. This usually takes a few minutes." |
| Frozen balance banner (no BVN) | "Your balance of ₦{amount} is safe. Verify your BVN to use it." button "Verify BVN" |
| Push + email `anchor_account_moved` | title "Your new Timpbills account", body "Your balance is now in your new account: {bank_name}, {account_number}. Use this number to add money from any bank." |
| Push + email `anchor_bvn_needed` | title "Verify your BVN", body "Timpbills accounts now need a BVN. Your balance of ₦{amount} is safe. Verify your BVN in the app to use it." |
| Push + email `dva_retiring_reminder` | title "Your old account number stops soon", body "From {date}, money sent to your old Timpbills account number will not arrive. Use your new number: {bank_name}, {account_number}." |
| Email subject lines | "Your new Timpbills account number", "Verify your BVN to use your balance", "Your old Timpbills account number stops soon" |

## Review Focus

1. A balance is never moved twice: script rerun, auto-migrate on activation and the batch racing on one user give one outbox row (unique `user_id`, money lock, wallet row lock). (Tasks 5, 9.)
2. The mirror is never credited by a migration completion (L8). The `migrating` lock clears only on completion. (Task 5.)
3. A late DVA credit during or after migration lands exactly once and only after Anchor confirms (L11). (Tasks 6, 9.)
4. A user outside the staff list sees no Anchor surface and no behaviour change in staff mode; background settlement is never gated. (Task 1.)
5. The P2P gate checks both parties. (Task 1.)
6. BVN re-entry never logs or returns the BVN; wrong attempts are throttled. (Task 3.)
7. Old builds (no header) get 426 on money routes once the minimum is set, and nothing else breaks. (Task 2.)
8. Frozen Paystack wallets cannot spend after the switch but still receive credits. (Task 7.)
9. Row locks behave on real Postgres. (Task 9.)

---

### Task 0: Facts before building (builder, read-only; production query only on N5 = yes)

**Files:** `timp/docs/research/anchor-phase7/README.md` (scrubbed).

- [ ] Prod census by a read-only SQL script run by Adebayo or the lead with his OK (N5): count of users by `kyc_level`; wallets with balance > 0 by tier; total balance kobo (all, BVN-verified, not verified); live `virtual_accounts` count; DVA credits in the last 30 and 90 days (count, kobo); pending/processing card funding and bill txs. Counts and totals only.
- [ ] Which app builds are in each store today (Adebayo or store console). Sets the R1 build number and the minimums.
- [ ] Paystack docs: the deactivate dedicated account call and what a sender's bank sees after deactivation (assumption until read). Whether Paystack settles DVA money to the company bank automatically and on what schedule.
- [ ] Anchor docs or support: any maximum balance on a TIER_2 deposit account (N12 item 4); the Master funding route (NIP into the Master NUBAN).
- [ ] Confirm the notification category users cannot switch off (L14).
- [ ] README: facts table and consequences; tell the lead before Task 5 freezes the batch rules.

### Task 1: Rollout gate (PR A)

**Files:**
- Create: `app/services/anchor_rollout.py`.
- Modify: `app/api/v1/endpoints/anchor_account.py`, `app/api/v1/endpoints/kyc.py`, `app/services/kyc_service.py`, `app/api/v1/endpoints/transfers.py`, `app/services/bank_out_gate.py`, `app/services/anchor_money_service.py` (`guard_enabled(user)`, `guard_p2p_enabled(sender, recipient)`), `app/services/p2p_recipient_service.py` (recipient must pass the gate; else the phase 5 "not activated" copy), `app/api/v1/endpoints/wallet.py`.
- Test: `tests/services/test_anchor_rollout.py`, `tests/api/test_rollout_gate_endpoints.py`.

- [ ] **Step 1:** Failing tests:
  - `test_absent_setting_is_staff_mode_fail_closed`; `test_off_mode_blocks_everyone`; `test_staff_mode_only_listed_ids`; `test_public_mode_everyone`; `test_env_flag_off_wins_over_public`; `test_malformed_id_in_list_ignored_and_logged_once`.
  - Endpoints in staff mode for a non-listed user: `GET /anchor/account` returns `{"enabled": false}`; `/kyc/config.anchor_enabled` false; `POST /kyc/verify/start` with BVN behaves as today (no profile required, BVN not retained, no Anchor enqueue); `/transfers/*` 503; `GET /wallet` flags as today.
  - Listed user: all of the above on.
  - `test_p2p_blocked_when_recipient_not_listed`.
  - `test_webhook_and_sweeps_not_gated_by_rollout` (a staged credit for a listed user settles while the setting is `off`).
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. `grep -n "settings.ANCHOR_ENABLED" app/` before and after; every remaining hit is a background path, listed in the ledger with why.
- [ ] **Step 4:** Run, plus `tests/api/test_anchor_account*.py`, `tests/services/test_kyc_service*.py`, `tests/api/test_p2p_lookup.py`, `tests/api/test_bank_resolve.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): per-user rollout gate with a staff allow-list`.
- [ ] **Step 6:** Opus review (Review Focus 4, 5).

**Done when:** tests pass and the grep list shows no user-facing global check left.

### Task 2: Minimum app version (PR A)

**Files:** Modify `app/api/deps.py` (`require_supported_app`) and the routers listed in L4. Test: `tests/api/test_min_app_version.py`.

- [ ] **Step 1:** Failing tests: `test_minimum_zero_lets_everything_through`; `test_missing_header_426_when_minimum_set`; `test_old_build_426_new_build_ok_per_platform`; `test_unparseable_header_treated_as_missing`; `test_non_money_routes_never_426` (login, profile, catalog, history, webhooks, admin); `test_426_envelope_shape_and_copy_no_dashes`.
- [ ] **Step 2:** FAIL. **Step 3:** Implement (settings read through `AppSettingService`, 60 s cache). **Step 4:** PASS.
- [ ] **Step 5:** Commit `feat(api): minimum app version gate on money routes`.

**Done when:** tests pass; a curl without the header on `POST /transfers/p2p` returns 426 only when the setting is above 0.

### Task 3: Existing verified users activate (PR A)

**Files:** Modify `app/api/v1/endpoints/anchor_account.py` (`POST /anchor/account/activate`, `activation_available`), `app/services/anchor_account_service.py` (`activate_existing(user, bvn, gender, address)`), `app/schemas/anchor_account.py`. Test: `tests/services/test_anchor_activate_existing.py`, `tests/api/test_anchor_activate.py`.

- [ ] **Step 1:** Failing tests: `test_tier2_with_matching_last_two_and_dob_enqueues_account`; `test_tier1_rejected_uses_normal_bvn_step`; `test_mismatch_last_two_422`; `test_no_passed_bvn_record_422`; `test_bvn_in_use_409`; `test_already_has_bvn_409`; `test_five_wrong_attempts_429`; `test_gender_address_collected_when_missing`; `test_never_logs_or_returns_bvn` (caplog + body); `test_gate_applies`.
- [ ] **Step 2:** FAIL. **Step 3:** Implement, reusing the phase 2 encryption and blind index helpers. **Step 4:** PASS plus `tests/services/test_anchor_account_service*.py`.
- [ ] **Step 5:** Commit `feat(anchor): existing verified users open an account by confirming their BVN`.
- [ ] **Step 6:** Opus review (Review Focus 6). Then PR A: local checks, push, PR to `develop` (no attribution, head branch checked), Opus whole-diff review, CI green. Report the link. Do not merge.

### Task 4: Schema (PR B)

**Files:** Modify `app/db/models/_enums.py` (`BookPurpose.migration`, `BookPurpose.dva_forward`, `SpendLockReason.migrating`), `app/db/models/__init__.py`. Create `app/db/models/anchor_wallet_migration.py`, `alembic/versions/202612100001_anchor_wallet_migration.py` (down_revision `202612090001` or the current single head). Test: `tests/db/test_anchor_wallet_migration_model.py`.

- [ ] Enum values in autocommit blocks (pattern `202612080001_anchor_p2p.py`). Table per L6: unique `user_id`, CHECK `amount_kobo >= 0`, index `(status, created_at)`. Downgrade drops the table and leaves the enum values (noted).
- [ ] Tests: `test_one_migration_per_user`; `test_amount_non_negative`; `test_new_enum_members_present`.
- [ ] One head; round trip on a scratch Postgres, then remove the container.
- [ ] Commit `feat(anchor): wallet migration table and purposes`.

### Task 5: `WalletMigrationService`, settle branch, auto-migrate, script (PR B)

**Files:** Create `app/services/wallet_migration_service.py`, `scripts/migrate_wallets_to_anchor.py`. Modify `app/services/anchor_money_service.py` (`_finish_credit` purpose `migration` branch, L8; `stage_credit` accepts the new purposes), `app/services/anchor_account_service.py` (L10: replace `flip_wallet_provider` call at activation), `app/services/wallet_service.py` and the KYC tier-upgrade path (L9), `scripts/backfill_wallet_provider.py` (docstring: superseded). Test: `tests/services/test_wallet_migration_service.py`, `tests/scripts/test_migrate_wallets_script.py`.

- [ ] **Step 1:** Failing tests:
  - Migrate: `test_zero_balance_flips_and_completes_no_outbox`; `test_positive_balance_one_commit_flip_lock_outbox_row`; `test_not_active_anchor_noop`; `test_already_anchor_noop`; `test_in_flight_paystack_tx_skipped`; `test_rerun_same_user_one_row`.
  - Settle: `test_completion_does_not_change_mirror`; `test_completion_clears_only_migrating_lock` (an `over_cap` lock stays); `test_failed_retries_new_reference_and_alerts_on_fifth`; `test_master_short_retries`; `test_kyc_upgrade_keeps_migrating_lock`.
  - Auto: `test_activation_migrates_existing_balance`; `test_activation_with_live_dva_still_migrates`.
  - Reconciler: `test_reconcile_skips_staged_migration`.
  - Script: `test_dry_run_writes_nothing_prints_counts_only`; `test_apply_refuses_when_master_below_total_plus_floor`; `test_batch_limit_and_resume`; `test_output_has_no_ids_or_names`.
- [ ] **Step 2:** FAIL. **Step 3:** Implement. **Step 4:** PASS, plus `tests/services/test_anchor_money_service.py`, `tests/services/test_anchor_money_service_p2p.py`, `tests/services/test_anchor_reconcile_in_flight.py`.
- [ ] **Step 5:** Commit `feat(anchor): move existing balances to Anchor by book transfer from Master`.
- [ ] **Step 6:** Opus review (Review Focus 1, 2).

### Task 6: Late DVA credits forwarded (PR B)

**Files:** Modify `app/api/v1/endpoints/webhooks.py` (the `dedicated_nuban` branch, about line 266), `app/workers/tasks/reconcile_tasks.py` (`reconcile_dva_funding`), `app/services/anchor_money_service.py` (`dva_forward` completion: mirror credit, tx success, `wallet_funded` push). Test: `tests/api/test_webhooks_dva_forward.py`, `tests/workers/test_reconcile_dva_forward.py`.

- [ ] Tests: `test_anchor_wallet_dva_credit_stages_forward_tx_processing_no_mirror`; `test_forward_completion_credits_mirror_once_and_pushes`; `test_paystack_wallet_unchanged`; `test_replayed_paystack_event_no_second_forward`; `test_dva_credit_during_staged_migration_forwards_separately`; `test_over_cap_forward_lands_and_locks`.
- [ ] Implement, PASS plus `tests/api/test_webhooks_paystack*.py`, commit `feat(anchor): forward late Paystack account credits through Master`.
- [ ] Opus review (Review Focus 3).

### Task 7: Public switch effects: frozen Paystack wallets, card retired (PR B)

**Files:** Modify `app/services/bill_service.py`, `app/services/gift_card_service.py`, `app/api/v1/endpoints/wallet.py` (`POST /fund` 410, `frozen_until_bvn`, `card_funding_enabled`), `app/schemas/wallet.py`, error copy module. Test: `tests/api/test_public_switch_effects.py`.

- [ ] Tests: `test_staff_mode_public_user_card_topup_works_as_today`; `test_public_mode_fund_410_copy`; `test_public_mode_paystack_wallet_purchase_403_bvn_required`; `test_public_mode_paystack_wallet_still_receives_dva_and_refunds`; `test_wallet_flags_public_mode`; `test_no_dashes_in_new_copy`.
- [ ] Implement, PASS, commit `feat(wallet): freeze Paystack wallets and retire card top up at the public switch`.

### Task 8: Notices and DVA deactivation tools (PR B)

**Files:** Modify `app/services/notification_service.py` + email templates beside `anchor_money_received` (L14 events), `app/integrations/paystack/client.py` + `fake.py` (`deactivate_dedicated_account`). Create `scripts/send_anchor_notices.py`, `scripts/deactivate_paystack_dvas.py`, and (only if N7 = b) `scripts/ops_payout_frozen_balance.py`. Modify `app/api/v1/endpoints/admin.py` + `app/services/admin_service.py` (L20). Test: `tests/services/test_notification_anchor_migration.py`, `tests/scripts/test_send_anchor_notices.py`, `tests/scripts/test_deactivate_dvas.py`, `tests/api/test_admin_migrations.py`.

- [ ] Tests: exact copy for each event, no dashes; `test_moved_notice_once_per_user`; `test_notice_script_dry_run_default_and_batch_pause`; `test_bvn_needed_only_to_unverified_with_balance_or_dva`; `test_deactivate_script_dry_run_then_marks_deactivated`; `test_admin_list_no_pii`.
- [ ] Implement, PASS, commit `feat(anchor): migration notices, DVA deactivation and admin migration list`.

### Task 9: Postgres concurrency tests (PR B)

**Files:** Create `tests/pg/conftest.py` (real Postgres engine from `DATABASE_URL`, skip otherwise, per-test schema cleanup), `tests/pg/test_concurrency_money.py`; modify `pyproject.toml` (`pg` marker). Check CI already runs them (its Postgres service; if the job forces SQLite, add one CI step `pytest tests/pg -m pg`).

- [ ] Two real sessions in two threads, a barrier before the critical section:
  - `test_two_purchases_same_user_one_wins_mirror_consistent`.
  - `test_p2p_and_purchase_race_one_wins`.
  - `test_migrate_twice_concurrently_one_outbox_row`.
  - `test_dva_forward_and_migration_race_balance_correct`.
  - `test_settle_same_book_row_twice_one_credit`.
  - `test_settle_nip_webhook_and_sweep_race_one_refund`.
  - `test_for_update_populate_existing_sees_committed_balance`.
- [ ] Run once locally against a scratch Postgres container (only this module), remove the container, then CI. Commit `test(anchor): Postgres two-session concurrency tests`.
- [ ] Opus review (Review Focus 9). Then PR B: local checks, PR to `develop`, Opus whole-diff review, CI green. No merge.

### Task 10: SOP, checklist, runbook draft (after PR A and B open)

- [ ] SOP `docs/sop/2026-12-XX-anchor-phase7-cutover.md`: what, why, how, decisions, files; operate (settings `anchor_rollout`, `anchor_staff_user_ids`, `min_app_build_ios`, `min_app_build_android`, Master float alert value, with SQL); scripts and their dry runs; alerts (`anchor_migration_stuck`, `anchor_migration_summary`, `paystack_liability_nonzero` plus the phase 3 to 6 alerts); rollback.
- [ ] Update phase 4 SOP (spec 5.9 superseded, card retired), phase 2 SOP (activation path), and the checklist phase 7 section with Tasks 0 to 17.
- [ ] Runbook `docs/deployment/anchor-cutover-runbook.md` (content in "Cut-over runbook" below).

### Task 11 (mobile R1): version header, update screen, activation, banners

**Files (under `timpbills/`):**
- Create: `lib/core/network/app_version_interceptor.dart` (adds `X-App-Version` and `X-App-Platform` from `package_info_plus`, already a dependency), `lib/features/app_update/presentation/pages/update_required_page.dart` (store links), `lib/features/anchor_account/presentation/pages/activate_account_page.dart` (BVN field, gender and address when missing), `lib/features/anchor_account/presentation/widgets/migration_banner.dart` (activation, moving, frozen states).
- Modify: `lib/core/network/api_client.dart` (register the interceptor; a 426 `APP_UPDATE_REQUIRED` routes to the update page once), the account DTO (`activation_available`), wallet DTO (`frozen_until_bvn`), `tx_display.dart` (forwarded DVA funding shows as "Money received"), error map (`BVN_REQUIRED`, `BVN_MISMATCH`, `ALREADY_ACTIVATED`, `CARD_FUNDING_RETIRED`), `routes.dart` + `app_router.dart`.
- Test: `test/core/network/app_version_interceptor_test.dart`, `test/features/app_update/update_required_page_test.dart`, `test/features/anchor_account/activate_account_page_test.dart`, `test/features/anchor_account/migration_banner_test.dart`.
- [ ] Failing tests: header present on every request; 426 opens the update page once; activation happy path and each error; banner text per state (exact copy, no dashes); card options hidden when `card_funding_enabled` is false (already true in `payment_method_sheet.dart`; pin with one test per bill page).
- [ ] Implement, PASS, `flutter analyze`, eyeball on the iOS simulator, commit `feat(anchor): app version header, update screen, account activation and migration banners`. Push `main` after PR B is open. Bump the build number (Task 0 decides it). Card code and PendingBillIntent are **not** deleted in R1 (they go dark by flag; deleted in R2, Task 17).

### Task 12: Old-build behaviour check (lead, before setting any minimum)

- [ ] On the simulator, install the store build (or check out its tag) against staging with `min_app_build_ios` set: tap a bill purchase, fund, and transfer. Record what the user sees for the 426 (does the old error view show the server message?). If it shows a generic error, the N8 switch notice and the store listing text carry "please update" instead. Captures to the FE guide.

### Task 13: Staging journey, captures, FE guide, iOS simulator pass (after the lead merges A and B on Adebayo's word)

- [ ] **Step 1:** Staging on the merge commit, `anchor_rollout = public` (inserted before merge, L3). Run the staff mode checks by setting `anchor_rollout = staff` with test user 2 only, then back to public.
- [ ] **Step 2:** Captures to `docs/fe-integration-captures/anchor-phase7-staging/` (placeholders; README maps `[P7-nn]`):
  - Gate: non-listed user `GET /anchor/account`, `/kyc/config`, `/transfers/p2p/lookup` (503), listed user the same.
  - 426 with no header, 200 with a new header.
  - Activation of a tier 2 staging user with a Paystack wallet and a balance: `POST /anchor/account/activate` errors (mismatch, in use, throttle) and success; account reaches `active`; migration row `staged` then `completed`; `GET /wallet` before, during (spend-locked, `migrating`) and after; mirror equals Anchor; notification row.
  - Migration script dry run and `--apply` on a second staging user (counts only).
  - DVA forward: a Paystack test-mode DVA credit (or a signed replay of a captured `dedicated_nuban` event through the staging webhook, labelled as such) for a migrated user: tx `processing` then `success`, mirror and Anchor equal.
  - Public switch: `POST /wallet/fund` 410, a frozen Paystack wallet purchase 403, `frozen_until_bvn`.
  - Notices script dry run and one `--apply` to the test users.
  - DVA deactivate script dry run (Paystack test mode `--apply` on one test DVA if test mode allows).
- [ ] **Step 3:** `docs/fe-integration-guide-anchor-migration.md` from those captures only. Traps: `activation_available` vs `bvn_step_available`; `frozen_until_bvn` and `spend_locked` with reason `migrating` are different states; 426 can come from any money route; a forwarded DVA credit is `processing` before `success`. Mark **NOT verified live**: real Paystack DVA deactivation effect on senders, real Anchor Master funding by NIP, live migration volume, old-build 426 rendering on Android (no emulator).
- [ ] **Step 4:** iOS simulator pass vs staging (one simulator):
  1. Old store build: a money action shows the update message (Task 12 result).
  2. R1 build, tier 2 user with a Paystack wallet: banner "Get your new Timpbills account"; activation with a wrong BVN shows the mismatch copy; the right one opens the account.
  3. Balance moving banner, then the new account card and the push or `notification_logs` row; balance unchanged.
  4. Pay a ₦100 bill from the moved balance.
  5. Unverified user with a balance in public mode: frozen banner; paying shows the BVN copy; no card options anywhere.
  6. Staff mode with the user not listed: the app looks exactly like today's Paystack app.
  Pass = all six.

### Task 14: Production readiness (Adebayo and lead; nothing user-visible)

Prerequisites, each ticked in the runbook with a date:
- [ ] PR A and B merged to `develop`, staging pass done, develop to main PR merged on Adebayo's word, prod deployed. `anchor_rollout` row in prod **before** the env flag: `staff`, with the N2 ids; `anchor_bank_out_enabled = false`; `min_app_build_* = 0`.
- [ ] Adebayo: live Anchor API key, live webhook secret (10 random characters) and `ANCHOR_BASE_URL` live in the prod env file; `ANCHOR_ENABLED=true` (N12). Live webhook registered to the prod URL in AtLeastOnce mode; first live event checks the signature form and sender IP allow-list (phase 1 logs which form matched).
- [ ] Anchor: customer limits ₦5M (tier 3) (N12). Double credit (phase 3 I3) is settled by the live ₦10k inbound in Task 15 plus the `anchor_drift_overcredit` alarm (R1-p7), not by asking Anchor.
- [ ] Master funded for the live proof (₦20,000 is enough); Master float alert set.

### Task 15: Live proof in production, staff accounts only (Adebayo with the lead; N2, N3)

Each step records time, balances before and after (app, Anchor, Master), and scrubbed payloads into `timp/docs/research/anchor-live-proof/`. A step that surprises us stops the stage.
1. **Accounts:** both staff accounts open Anchor accounts in prod (BVN step or L5 activation). KYC rejection shape captured if one happens.
2. **₦10,000 inbound** from Adebayo's bank to his staff account number: `nip.inbound.completed` payload captured (still missing from phase 1), credit once, push, reconciler `matched`. Check whether Anchor took any inbound levy on ₦10,000 (phase 6 N4 follow-up).
3. **₦100 bill + forced refund:** one ₦100 airtime that succeeds; one bill forced to fail (an invalid smartcard or meter that VTPass rejects after debit; the lead picks one that fails at the provider, not at validation) so the refund runs Master to user. Mirror equals Anchor after both.
4. **₦100 P2P** between the two staff accounts: both sides instant, free, reconciler `matched` for both.
5. **₦100 to Adebayo's own bank** (`anchor_bank_out_enabled` true for this step only, staff only by the gate): arrival time; whether Anchor's ₦50 came from **Master** (Master before and after) or the user; real `nip.transfer.successful` payload; what his bank statement shows (phase 6 N6).
6. **₦10,000 to the same bank:** whether and when ₦50 stamp duty left the user's account; set `anchor_nip_stamp_duty_mode` from the result (phase 6 N4: `anchor_deducts` or `none`); reconciler `matched`. Then `anchor_bank_out_enabled` back to false until the public switch is stable (L21).
7. **NIP return:** if any transfer fails after pending or reverses, capture it (L22).
8. **Postgres concurrency:** Task 9 green on CI for the merged head (prod gate).
9. **App release:** R1 live in **both** stores, with card top-up hidden (by flag) and the update screen. Then set `min_app_build_ios` / `min_app_build_android` to the R1 builds.

Done when all nine are ticked and the drift list is empty.

### Task 16: Public cut-over (runbook, on N9's date)

Gates, all green: Task 15 done; Master funded per N4 (census total of moves plus spare); R1 in both stores and the minimums set; Anchor customer limits raised to ₦5M (the written answer was dropped by R1-p7); no open drift; no stuck outbox rows; on-call (Adebayo and the lead) for the day.

Steps in order (each a runbook line with the SQL or command and a "watch" item):
1. Fresh census dry run: `migrate_wallets_to_anchor.py` (no `--apply`): counts and Master needed vs available.
2. `anchor_rollout = public`. Watch: signups reaching `active`, `/wallet/fund` 410 counts, 426 counts, error rate.
3. Notices: `send_anchor_notices.py switch --apply` (BVN users get "your account is moving" in-app banner; unverified users with money or a DVA get `anchor_bvn_needed`).
4. Migration batches: `--apply --batch 100`, first batch of 10 by `--max-total-kobo` cap, check every row `completed` and the drift list empty, then batches of 100 with a 5-minute check between. Users who are tier 2 or 3 but have no stored BVN move only after they activate (L5, auto-migrate L10); the banner drives them.
5. Watch for the first hour, then daily for the window: `anchor_drift_*`, `anchor_book_credit_stuck`, `anchor_migration_stuck`, Master float alert, `anchor_master_short_for_fees`, `card_funding_on_anchor_wallet`, `anchor_migration_summary`, Sentry new issues, support inbox.
6. Bank-out to the public: `anchor_bank_out_enabled = true` once day 1 is clean (L21).
7. Day N1 minus 7: `send_anchor_notices.py dva_reminder --apply`.
8. Day N1: `deactivate_paystack_dvas.py` dry run, then `--apply`. Forwarding stays on for stragglers.

### Task 17: Window close and cleanup (PR C and mobile R2)

- [ ] Backend PR C `chore/anchor-phase7-retire-card-rail`: delete card top-up (`POST /wallet/fund` route and schema, card branches of `reconcile_pending_payments`, Paystack `initialize`/`verify` callers), keep the Paystack webhook (DVA forward and late card flags) and `card_funding_guard` until N11's 90 days end; delete the DVA provision endpoints (`/wallet/virtual-account` POST) and `reconcile_pending_dva_assign`; keep `VirtualAccount` data and model (history reads it). Only after: no `pending` card funding tx, no live DVA. Tests updated, local checks, PR, review.
- [ ] Mobile R2: delete PendingBillIntent (`lib/features/bills/state/pending_bill_intent.dart` and its uses in cable, airtime, intl airtime, data, education, electricity pages, `funding_status_page.dart`), card top-up (`fund_wallet_page.dart` card entry, `paystack_checkout_page.dart`, fund DTOs and controller, "Pay with card" in `payment_method_sheet.dart`), DVA setup pages (`dva_setup_page.dart`, `dva_status_page.dart`, `dva_fund_card.dart`) and their tests. Raise the minimum builds to R2 only if R1 keeps a broken card path (it should not).
- [ ] SOP and checklist final ticks; memory and handoff updated.

## Migrations

One in PR B: `202612100001_anchor_wallet_migration.py`: enum values `book_purpose_enum` + `migration`, `dva_forward`; `spend_lock_reason_enum` + `migrating` (autocommit, irreversible, noted); table `anchor_wallet_migrations`. No data migration (the script moves money; Alembic never does). PR C has no migration (tables and enum values stay for history).

## Cut-over runbook and rollback (summary; full text in `docs/deployment/anchor-cutover-runbook.md`)

**Flag order forward:** `anchor_rollout=staff` + ids, then `ANCHOR_ENABLED=true` (env, Adebayo), then live proof (with `anchor_bank_out_enabled` on briefly), then `min_app_build_*`, then `anchor_rollout=public`, then migration batches, then `anchor_bank_out_enabled=true`, then DVA deactivation at window end.

**What to watch** (alerts already built unless marked new): reconciler drift (`anchor_drift_overcredit`, `anchor_drift_undercredit`), `anchor_mirror_above_available`, `anchor_book_credit_stuck`, `anchor_migration_stuck` (new), Master float alert and `anchor_master_short_for_fees`, `anchor_nip_stuck`, `anchor_nip_unmatched`, `anchor_book_unmatched`, `card_funding_on_anchor_wallet`, `anchor_migration_summary` (new), `paystack_liability_nonzero` (new, after window). Any drift during the first day pauses the batches.

**Rollback:**

| Stage reached | How to roll back | Notes |
|---|---|---|
| Staff mode (before public) | `anchor_rollout = staff` stays, or `off`; env flag off if needed | Public never saw anything. Staff money at Anchor keeps settling (background not gated). |
| Public, before any migration batch | `anchor_rollout = staff` | Card top-up and Paystack spending come back for everyone at once (the switch drives both). New signups already on Anchor stay on Anchor (their money is there). |
| Public, after batches started | **Forward-fix only.** Stop the batches. `anchor_money_out_enabled = false` stops purchases and transfers from Anchor wallets without a deploy (credits keep draining). `anchor_bank_out_enabled = false` for bank-out alone. | Moving money back from Anchor to Paystack would re-create the licence exposure and needs per-user book transfers back to Master; not built, done by hand only for a single user if ever. |
| Code rollback | Revert the merge on develop then main. Keep the migration and enum values. Wait until no migration row is `staged` and no outbox row is `sending`. | Never downgrade the migration while rows exist. |

## Risks

| Risk | Mitigation |
|---|---|
| Balance moved twice (rerun, auto-migrate and batch racing) | Unique `user_id` row, money lock plus wallet row lock, one commit; Postgres race test (Task 9) |
| Mirror doubled by the migration credit | L8 never credits the mirror for `migration`; test `test_completion_does_not_change_mirror` |
| Master short mid-migration | Script refuses `--apply` below total plus floor; credits retry forever; float alert; user sees "moving your balance" |
| Late DVA credit lost or doubled | Paystack event dedupe plus phase 4 outbox key; forward only after Anchor confirms (L11) |
| Old builds keep offering card top-up | Card rail returns 410 for everyone at the switch; minimum build gate; old error view behaviour checked (Task 12) |
| Public user sees Anchor in staff mode | Gate fails closed; every user-facing check moved to `anchor_enabled_for` with a grep audit (Task 1) |
| Anchor caps tier 2 balances below a user's balance | Task 0 and N12 item 4; if a cap exists, the script skips over-cap users and they move after a tier 3 upgrade (follow-up), never partial |
| Wrong BVN attached on activation | Last 2 digits plus DOB plus Anchor's own check plus blind index; throttle (L5, N6) |
| Notices spam on rerun | Once per user in the DB (`notified_at`, notification log check) |
| A frozen no-BVN balance is never claimed | N7 ops payout path; monthly reminder; `paystack_liability_nonzero` report |
| Row locks unproven on SQLite | Postgres module in CI (Task 9) before public |

## Assumptions (not confirmed from code)

1. The store builds are ≤ 1.2.7+10 and send no version header (no header code exists in `lib/core/network/`; what the stores hold is unconfirmed).
2. Old builds show the server `message` for an unknown 426 code (Task 12 checks).
3. Paystack offers a deactivate dedicated account API (`DELETE /dedicated_account/{id}`) and senders' banks then refuse the transfer (Task 0).
4. Paystack settles DVA and card money to the company bank automatically; the Master top-up is a manual transfer from that bank to the Master NUBAN.
5. A notification category exists that users cannot switch off (L14; Task 0).
6. Anchor does not cap tier 2 account balances below our users' balances (Task 0, N12).
7. Production user and balance counts are small enough for batches of 100 (Task 0 census).
8. A VTPass purchase can be forced to fail after debit in prod with a harmless input (Task 15 step 3; the lead picks it on the day).

## Follow-ups (out of phase 7)

- Inbound levy row for credits of ₦10,000 and above, if live shows Anchor takes it.
- Fee to REVENUE instead of Master (phase 6 follow-up).
- Over-cap balance moves after a tier 3 upgrade, if Anchor caps tier 2 balances.
- Paystack account closure after N11's 90 days; remove the Paystack webhook and client then.
- Third-party pen test of the Anchor surface (internal pen test approved for staging).

### Critical files
- `/Users/adebayovictor/Documents/mobile/timp/.worktrees/anchor-phase7-plan/app/services/anchor_money_service.py` (`stage_credit`, `_finish_credit`, `guard_enabled`)
- `/Users/adebayovictor/Documents/mobile/timp/.worktrees/anchor-phase7-plan/app/services/anchor_account_service.py` (`flip_wallet_provider`, activation)
- `/Users/adebayovictor/Documents/mobile/timp/.worktrees/anchor-phase7-plan/app/api/v1/endpoints/anchor_account.py`, `kyc.py`, `transfers.py`, `wallet.py`, `webhooks.py`
- `/Users/adebayovictor/Documents/mobile/timp/.worktrees/anchor-phase7-plan/app/workers/tasks/reconcile_tasks.py` (`reconcile_dva_funding`)
- `/Users/adebayovictor/Documents/mobile/timp/timpbills/lib/core/network/api_client.dart`, `lib/core/widgets/inputs/payment_method_sheet.dart`, `lib/features/bills/state/pending_bill_intent.dart`
