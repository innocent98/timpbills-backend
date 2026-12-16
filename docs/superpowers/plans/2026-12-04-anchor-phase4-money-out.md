# Anchor BaaS Phase 4: Money Out (bills, gift cards, refunds, rewards on book transfers) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** For a user whose wallet provider is `anchor`, every naira that leaves or returns to their wallet moves at Anchor first: a purchase (bill, intl airtime, education, Showmax, gift card) is a book transfer from the user's deposit account to our Master account and only then a VTPass or Sogo call; a refund or referral reward is a book transfer from Master back to the user that is retried until it lands; `wallets.balance` changes only after Anchor says `COMPLETED`. Card top-up is gone for these users: money in is a bank transfer to their account number only. `book.transfer.*` webhooks are confirmed by fetching the transfer, and test user 1's ₦500 drift is resolved as a confirmed movement.

**Architecture:** One service, `AnchorMoneyService`, owns every Anchor book transfer that touches a user account, backed by a new outbox table `anchor_book_transfers` (one row per money movement, deterministic Anchor reference `<base>-a<n>`, status machine). **Debits are synchronous** inside `BillService._execute_bill` (send, wait for `COMPLETED`, mirror-debit, then call the provider). **Credits are staged** in the caller's DB transaction (refund or reward tx row in `processing` + an outbox row), sent right after commit by a Celery task, and swept every minute until Anchor confirms; only then is the mirror credited and the refund or reward tx set `success`. The `book.transfer.*` webhook, the outbox sweep and an ops script all settle through the same idempotent `settle(row)` path, keyed on the Anchor transfer id (`wallet_credit_keys.key = "anchor_bk:<id>"`). Paystack-provider wallets keep today's code path unchanged.

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Celery beat (`asyncio.run` in tasks, `shutdown_http()` in `finally`, as `anchor_tasks.py`), Redis locks (as the gift card purchase lock), httpx via `app/integrations/anchor/`, pytest. Flutter: Riverpod, freezed, Dio.

**Spec:** `/Users/adebayovictor/Documents/mobile/timp/docs/specs/2026-12-01-anchor-baas-design.md` sections 2 (anti-goals), 4, 5.1, 5.4, 5.7, 5.9 (now superseded, see L2), 5.10, 8, 10 phase 4, 12. Evidence: `timp/docs/research/2026-12-01-anchor-api-notes.md` §7 Book transfer, §0 gaps; spec §4 [cap 71-81, 114-133]; backend `docs/research/anchor-phase4-book-transfer-events/` (book events are pointers only; `account` = source, `destinationAccount` = receiver); phase 3 ledger `timp/docs/ledgers/2026-12-03-anchor-phase3-money-in/progress.md`; phase 3 SOPs `docs/sop/2026-12-03-anchor-phase3-money-in.md`, `docs/sop/2026-12-03-anchor-inbound-payments.md`. Existing primitive: `app/integrations/anchor/safe_send.py` (`send_book_transfer_safely`, lookup-before-send, built in phase 1).

> **APPROVED by Adebayo 2026-12-03 21:12 WAT** ("Approve, A + L12 yes"): plan as written; L3 = option A; L12 = yes (credit confirmed Master to user book transfers we did not start; apply test user 1's ₦500 with the script, dry run first, `--apply` only on his go).

## Lead's calls in this plan (approved 2026-12-03)

| # | Call | Why |
|---|---|---|
| L1 | **Route by the wallet's current provider.** `wallets.provider == anchor` takes the Anchor path for every debit and credit (including a refund of a purchase made before the flip); `paystack` keeps today's code byte for byte. If `ANCHOR_ENABLED` is off or the app setting kill switch `anchor_money_out_enabled` is false, an `anchor` wallet's purchases return 503 `PAYMENTS_UNAVAILABLE` (no money moves) while the credit outbox keeps draining. | Any credit to an `anchor` mirror that Anchor did not make is drift by definition. The kill switch lets ops stop purchases without a deploy, and never strands owed refunds. |
| L2 | **No card top-up for `anchor` wallets.** `POST /wallet/fund` returns 409 `CARD_FUNDING_UNAVAILABLE` for them; `GET /wallet` gains `provider` and `card_funding_enabled`. The app hides every card option (Fund page amount entry, "Pay with card" in the payment method sheet, the PendingBillIntent card detour on cable, airtime, intl airtime, data, education, electricity) and offers "Add money by bank transfer" with the account number instead. A Paystack `charge.success` that still arrives for an `anchor` wallet (checkout opened before the flip) is **not** credited to the mirror: tx flagged `needs_ops_review`, ERROR `card_funding_on_anchor_wallet`, ops refunds the card in the Paystack dashboard. Spec 5.9 and the card floor in 5.10 are superseded; the SOP records it. | Adebayo: "we will not be using a card top-up again, if we're operating as a fintech". Only staging has `anchor` wallets today, so the in-flight case is near zero; booking it from Master would re-create the card rail we are removing. |
| L3 | **Users not on Anchor (no BVN): DECIDED option A (Adebayo 2026-12-03).** Spec D4 says they "browse and pay bills by card only", and that card path is today a card top-up into the wallet (money held in our Paystack merchant balance, the licence exposure we are leaving). **Recommendation: Option A**, from the phase 7 cut-over a user must finish BVN (get an Anchor account) to pay for anything; no-BVN users browse only, and the card rail and PendingBillIntent are deleted then. Option B keeps D4 as written (card top-up stays for `paystack` wallets forever, two money rails). Option C builds a new card checkout per bill with no stored balance (new build, Paystack still holds funds until settlement). **Phase 4 builds the same thing under A, B or C** (card off for `anchor` wallets only; `paystack` wallets unchanged), so this does not block the build; it decides phase 7. | It contradicts D4, so it is his call; A is simplest and matches "operating as a fintech". |
| L4 | **New outbox table `anchor_book_transfers`** (Task 1) holds every book transfer we initiate: direction `debit` (user to Master) or `credit` (Master to user), purpose, amount in kobo, `base_reference` (unique), `last_attempt`, `anchor_transfer_id` (unique), status `queued`, `sending`, `completed`, `failed`, `late_completed`. A `Payment(provider="anchor", provider_reference="anchor_bk:<transfer id>", status=success)` is written on the bill, refund or reward tx when it completes (one Payment per tx stays true). | Spec 5.1 wants one Anchor transfer per money tx, linked by a deterministic reference. A credit must survive a crash between "staged" and "sent"; a Payment row cannot exist before the Anchor id is known. |
| L5 | **Debit flow (purchases), synchronous, under a per-user Redis lock** `anchor:money:<user_id>` (TTL 90 s, as the gift card lock): spend-lock check, mirror pre-check (`balance >= amount`, else 422 `INSUFFICIENT_BALANCE`, no Anchor call), outbox row `sending` committed, `send_book_transfer_safely(user -> Master, base_reference=f"{tx.reference}-D", max_attempts=1)`. `COMPLETED`: mirror debit with key `anchor_bk:<id>` + Payment + tx `processing` in one commit, then the provider call exactly as today. Definite `FAILED` or "never sent": tx `failed`, mirror untouched, provider never called. Lock busy: 409 `TX_IN_FLIGHT`. | Serialising one user's debits makes the mirror pre-check meaningful; a user firing two purchases in the same second is rare and gets the existing retry code. `max_attempts=1` because a debit is never retried behind the user's back. |
| L6 | **Unknown debit outcome** (create timed out and the lookup cannot see it): tx stays `pending`, response is the existing pending placeholder, **VTPass is not called**. The outbox sweep looks the reference up: absent or `FAILED` after 2 minutes -> tx `failed` (no money moved); `COMPLETED` -> mirror debit, tx `failed` with reason `anchor_debit_late`, normal refund (L7). Never "continue the purchase" minutes later. | The user may have retried or left; delivering airtime minutes later is surprising, refunding is not. Anti-goal "a transfer re-sent blindly after a timeout". |
| L7 | **Credit flow (refunds, rewards), staged then sent.** Every refund site (`BillService._refund_and_credit`, `GiftCardFinaliser._stage_refund`, admin manual refund, Paystack `charge.failed`/reconcile refund branches if they ever meet an `anchor` wallet) calls `AnchorMoneyService.stage_credit(...)` instead of `WalletService.credit` when L1 says anchor. The refund tx is created `processing` (not `success`), the outbox row `queued`, both in the caller's commit. A session `after_commit` hook enqueues `send_anchor_book_transfer(row_id)`; the beat sweep `settle_anchor_book_transfers` (every minute) is the backstop. On `COMPLETED`: mirror credit (`OverCapPolicy.LOCK`, key `anchor_bk:<id>`), refund tx `success`, Payment row, then the existing "Your ₦X is back in your wallet" push. | Refund call sites hold row locks and some are sync; an HTTP call must never run under a row lock. "Back in your wallet" must be true when sent. |
| L8 | **A credit is never abandoned.** Retry with a new attempt reference (`-a2`, `-a3`, ...) after a definite `FAILED`, backoff 30 s, 1, 2, 5 min then every 15 min, forever. ERROR `anchor_book_credit_stuck` on the 5th failure and then at most hourly per row (Sentry). `INSUFFICIENT_BALANCE` on Master is just a failure to retry (ops tops up Master). Admin list + manual "retry now". `send_book_transfer_safely` gains `start_attempt` so a long-lived row does not re-look-up every old attempt. | "Never lose the money". A stuck refund is visible to the user as `processing` and to ops as an alert. |
| L9 | **Refund over KYC cap:** Anchor credits always use `OverCapPolicy.LOCK` (credit in full, spend-lock). **Rewards:** keep today's referral rules (cap pre-check voids the reward before any money moves), with the projection including queued credits. | Money that lands at Anchor cannot be refused. Today refund credits use `RAISE` (a refund over cap raises `KycCapExceeded`); on Anchor that would strand money at Anchor with no mirror. |
| L10 | **Rewards and clawbacks get transaction rows** for `anchor` wallets: new `TransactionType.reward` (credit, title "Referral reward") and `reward_clawback` (debit). Paystack wallets keep the current row-less credit. Clawback is a debit book transfer sent by the referral sweep; Anchor `INSUFFICIENT_BALANCE` defers it exactly like today's `InsufficientBalance`. | Today `ReferralService` and `referral_tasks` move `wallets.balance` with **no tx row**, so there is no reference to tie an Anchor transfer to and no history line. Legacy wallets retire in phase 7. |
| L11 | **`book.transfer.*` webhooks:** register `book.transfer.successful` and `book.transfer.failed` (and add them to `ANCHOR_MONEY_EVENT_TYPES` for the replay sweep); `book.transfer.initiated` is stored, no money. The handler takes `relationships.transfer.data.id`, fetches `GET /transfers/{id}` (new client call; `None` on 404/412), and: (a) reference matches an outbox row -> `settle(row)`; (b) no row, `COMPLETED`, source = our Master, destination = an active Anchor account of ours -> **apply as a confirmed external credit** (L12); (c) anything else touching our accounts (a user account as source, user to user) -> ERROR `anchor_book_unmatched`, no money, drift catches it. Same DB-transaction-with-`processed` rule as phase 3. | Payload is a pointer only (no amount, status or reference). The sync response stays primary; the webhook only prompts a fetch. |
| L12 | **Unmatched Master to user book transfers are credited (Adebayo: yes, 2026-12-03).** A confirmed `COMPLETED` book transfer from Master into a user's account that we did not initiate (a dashboard transfer by an Anchor dashboard user, e.g. ops compensation or sandbox "Simulate Transfer") becomes a `wallet_funding` tx (`funding_channel: "anchor_book"`, title "Money received from Timpbills"), credit key `anchor_bk:<id>`, push "Money received". **Test user 1's ₦500 drift (`ecf375be`)** is resolved by `scripts/apply_anchor_book_transfer.py <transfer id>` (dry run, then `--apply` on Adebayo's go) through that same path; the drift clears on the next pass. Alternative if he says no: such transfers only alert, and ops acknowledges the drift (the ₦500 then stays invisible to the user while it sits in their account). | The money is really in the user's account; the mirror must follow a confirmed movement (never a difference). Anyone with Anchor dashboard rights can already move Master money, so mirroring it adds no new power; it only makes it visible. |
| L13 | **Reconciler and in-flight movements:** an account with an outbox row in `sending`, or `queued` older than 30 s, is skipped for the balance comparison (outcome `skipped_in_flight`, `reconciled_at` not bumped). Otherwise a reconcile pass mid-purchase sees Anchor below the mirror and fires `anchor_drift_overcredit` as a false alarm. The reconciler still never debits or credits a difference. | Keeps the phase 3 alarm meaningful. |
| L14 | **Master account id** resolved with `list_org_accounts("MASTER")`, cached in Redis for 1 hour; exactly one MASTER required (else ERROR and 503 `PAYMENTS_UNAVAILABLE`). All purchase money goes to Master (fees included); nothing goes to REVENUE in phase 4. | Spec 5.4 says Master; no env var for Adebayo to set. Splitting the fee to REVENUE is phase 6's fee work. |
| L15 | **Anchor failures mapped for the app** (debits): `INSUFFICIENT_BALANCE` while the mirror says enough -> 422 `INSUFFICIENT_BALANCE` (same as today) plus ERROR `anchor_mirror_above_available`; `ACCOUNT_FROZEN` -> 403 `ACCOUNT_FROZEN`; any other `FAILED` reason (for example an Anchor per-account debit limit, string unknown until Task 0) -> 422 `PAYMENT_DECLINED`, reason logged; Anchor unreachable before anything was sent -> 503 `PAYMENTS_UNAVAILABLE`. | One message per thing the user can act on. Anchor's own limits apply to book transfers (api notes §7) but their failure strings are not documented. |
| L16 | **Production stays off** (`ANCHOR_ENABLED`) until: this phase's device smoke passes; a live ₦10,000 inbound test and one live ₦100 bill plus one forced refund pass on a staff account; Anchor's per-account limit is raised (Adebayo); Master holds a float; and the app release that hides card funding is live in both stores (an old app would offer card top-up to an `anchor` user and get 409). | Carries phase 3's L7 gate forward and adds what phase 4 needs. |

## Open questions for Adebayo (kept few)

1. **L3 (no-BVN users):** A (recommended: BVN required to pay, from phase 7), B (card top-up stays for them) or C (new card checkout per bill)? Not blocking phase 4.
2. **L12:** OK to credit a confirmed Master to user book transfer we did not start (dashboard transfers), and to apply test user 1's ₦500 that way with the script?
3. **Dashboard clicks (only if Task 0 cannot do it with the API key):** one book transfer from Master to a probe account, then press Resend on its `book.transfer.successful` event, so we see a delivery reach staging.

## Global Constraints

- Backend branch **`feature/anchor-phase4-money-out`** off `origin/develop` (`3be2fa8` or newer), in a worktree under `timp/.worktrees/anchor-phase4`; one PR to `develop`; **never merge** (the lead merges only on Adebayo's own "merge #N"). First commit on the branch: this plan. No `claude/` branch names anywhere.
- Mobile: commits to `main` in `/Users/adebayovictor/Documents/mobile/timp/timpbills`, after the backend PR is open. Pull `main` first; the tree carries uncommitted `*.g.dart` churn that is not ours: never commit, stash or reset it.
- **No AI attribution anywhere**: no Co-Authored-By, no "Generated with", no session links, in commits, PR bodies, comments.
- **Local checks only, never the full suite:** backend `poetry run ruff check app tests`, `poetry run ruff format --check` on touched files, `poetry run mypy app`, plus the touched test files (`.venv/bin/pytest <files> --no-cov -q` with the CI env block); Alembic single head + upgrade/downgrade/upgrade round trip on a scratch Postgres (remove the container after). Mobile `flutter analyze`, `dart format --set-exit-if-changed` on touched files, touched test files. **Never** the full suite, a shard, e2e, coverage or image scans on this Mac; CI runs them. A test run not done in a few minutes is killed and left to CI.
- Never the Android emulator. UI is eyeballed via headless PNG renders or ONE iOS simulator.
- Design-system components only (`AppText`, `AppButton`, `BrandTextField`, `context.semantic`); full-width bottom sheets; **no em or en dashes in any user-facing copy** (app, push, email).
- Never print, log, store or return secrets or PII (`ANCHOR_API_KEY`, webhook token, BVN/NIN, full account numbers, OTPs, phone numbers). Anchor bodies are never logged: type, ids, outcome, kobo only. **Adebayo edits `.env.staging` himself** (no new env var is planned; app settings are DB rows).
- Amounts: Anchor integer kobo; `Decimal(kobo) / 100` and `int(naira * 100)` via the existing `_kobo` helper only, never floats.
- Docs: SOP `docs/sop/2026-12-0x-anchor-phase4-money-out.md` (and update the phase 3 SOPs where 5.9 card funding or the overcredit note changes), ticks in `docs/checklist/master-build-checklist.md`, FE guide `docs/fe-integration-guide-anchor-money-out.md` **from live staging captures only**, gaps labelled inline.
- Reviews: Sonnet implements and runs per-task reviews; **per-task Opus review for Tasks 3, 4, 5, 6 and 7** (money movement and webhook); one Opus whole-diff review before the PR. At most 2 to 3 agents at once.

## Review Focus

1. Purchase: Anchor `COMPLETED` but the process dies before the mirror commit -> the sweep finds the row `sending`, looks it up, mirror-debits once, and the tx is failed and refunded (no VTPass call). (Task 4 `test_crash_after_anchor_completed_settles_once`.)
2. VTPass fails after the debit; the sync path, the VTPass webhook and `reconcile_pending_bills` race: exactly one refund tx, one outbox row, one Master to user transfer, one mirror credit. (Task 5 `test_refund_race_one_transfer`.)
3. The refund book transfer fails (Master short, Anchor 503) for an hour: row retried with new attempt references, never duplicated, alert fired, user sees the refund `processing`; it completes once Master is funded. (Task 5.)
4. Webhook, sweep and script all try to settle the same transfer id: one credit (shared key `anchor_bk:<id>`). (Task 6.)
5. A Paystack wallet's purchase, refund and referral are unchanged (snapshot of today's tests still green on the touched files).

---

### Task 0: Sandbox probes (builder, API key only, sandbox probe accounts)

**Files:** `timp/docs/research/anchor-sandbox-captures/2026-12-04-phase4/` (`NN-*.json` + `README.md`, scrubbed: no names, no full NUBANs).

Using only the two probe deposit accounts and Master (never a real user's account), capture:
- [ ] `POST /transfers` BookTransfer probe A -> probe B, 100 kobo: full response (does it carry `account`/`destinationAccount` relationships and `reference`?).
- [ ] `GET /transfers/{id}`, `GET /transfers/verify/{id}`, `GET /transfers/by-reference/{ref}` for it; unknown id (404 or 412?).
- [ ] Insufficient balance (amount above probe A's available): HTTP status, `status`, `failureReason`.
- [ ] Master -> probe A 100 kobo (proves our key can debit Master; needed for refunds).
- [ ] Freeze probe A, try a debit, unfreeze: `ACCOUNT_FROZEN` shape [cap 126-133 says FAILED].
- [ ] One large debit (₦1,000,000 from a funded probe, only if Master can fund it without touching real money; skip otherwise) to see whether a per-account limit failure string exists in sandbox.
- [ ] Is there a per-account transfer list (`GET /transfers?accountId=`)? Record yes/no (decides whether the reconciler backstop can list book transfers; if no, the webhook + outbox sweep + drift cover them).
- [ ] Watch staging `webhook_events` (read-only query, same access method as phase 3, lead's approval once) for the `book.transfer.*` and `transaction.created` deliveries these probes cause: types delivered, envelope, sender IP passed the allow-list. If none arrive in 10 minutes, record it and raise open question 3.
- [ ] Find test user 1's ₦500 book transfer id read-only (`GET /transactions?accountId=<user 1 deposit id>`, the 2026-12-03 ~14:47 WAT BookTransaction) and record the id and amount only.
- [ ] README: table of facts and their consequences (as phase 3's). Tell the lead before Task 2 freezes the parser.

### Task 1: Schema: outbox, tx types, kill switch

**Files:**
- Create: `app/db/models/anchor_book_transfer.py`; `alembic/versions/202612040001_anchor_money_out.py` (down_revision = current single head, `202612030001` unless develop moved)
- Modify: `app/db/models/_enums.py` (`TransactionType.reward`, `reward_clawback`; `BookDirection`, `BookPurpose`, `BookStatus`), `app/db/models/__init__.py`
- Test: `tests/db/test_anchor_book_transfer_model.py`

**Interfaces (produces):**
- `BookDirection`: `debit` (user -> Master), `credit` (Master -> user). `BookPurpose`: `purchase`, `refund`, `reward`, `clawback`, `external`. `BookStatus`: `queued`, `sending`, `completed`, `failed`, `late_completed`.
- Table `anchor_book_transfers`: `id` uuid pk; `user_id` FK users not null, indexed; `transaction_id` FK transactions not null; `direction`, `purpose`, `status` enums not null; `amount_kobo` bigint not null, CHECK > 0; `base_reference` string(64) not null unique; `last_attempt` int not null default 0; `anchor_transfer_id` string nullable unique; `failure_reason` string(60) nullable; `last_error` string(120) nullable (outcome code, never a body); `next_attempt_at` tz nullable; `alerted_at` tz nullable; `completed_at` tz nullable; timestamps. Unique `(transaction_id, direction)`. Index `(status, next_attempt_at)`.
- Migration: `ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'reward'` and `'reward_clawback'` in an autocommit block (pattern `202611270100_add_gift_card_tx_type.py:21`); downgrade drops the table and leaves the enum values (noted).
- App settings (rows, no env): `anchor_money_out_enabled` (default true), read via `AppSettingService`.

- [ ] **Step 1:** Failing tests: `test_base_reference_unique`; `test_one_row_per_tx_and_direction`; `test_amount_must_be_positive`; `test_anchor_transfer_id_unique_when_set`.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/db/test_anchor_book_transfer_model.py --no-cov -q`. Expected: FAIL.
- [ ] **Step 3:** Implement model + migration; `poetry run alembic heads` shows one head; upgrade, downgrade, upgrade on a scratch Postgres; remove the container.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): book transfer outbox table and reward transaction types`.

### Task 2: Anchor client: transfer fetch, parties, unknown outcome

**Files:**
- Modify: `app/integrations/anchor/client.py`, `fake.py`, `schemas.py`, `safe_send.py`, `errors.py`
- Test: `tests/integrations/test_anchor_client_transfers.py`, `tests/integrations/test_anchor_safe_send.py` (extend), `tests/integrations/test_anchor_fake_transfers.py`

**Interfaces (produces):**
- `TransferResult` gains `source_account_id: str | None`, `destination_account_id: str | None`, `created_at: str | None` (from `relationships.account` / `destinationAccount`, shapes per Task 0).
- `async get_transfer(transfer_id: str) -> TransferResult | None`: `GET /api/v1/transfers/{id}` (or `/transfers/verify/{id}`, whichever Task 0 shows is fresh); 404/412 not-found -> `None`.
- `errors.AnchorSendUnknown(AnchorUnavailable)`: raised by `send_book_transfer_safely` **only when a create was attempted** and neither the create nor the follow-up lookup gave an answer. A plain `AnchorUnavailable` from it now means "nothing was sent" (the first lookup failed). Existing callers that catch `AnchorUnavailable` still catch both.
- `send_book_transfer_safely(..., start_attempt: int = 1)`: loops `start_attempt .. start_attempt + max_attempts - 1`; returns the `TransferResult` and callers read `int(result.reference.rsplit("-a", 1)[1])` for the attempt used (or a new `attempt` field on the result).
- Fake: `create_book_transfer` records source and destination; `get_transfer`; `freeze(account_id)` makes debits from it `FAILED ACCOUNT_FROZEN`; `fail_next(..., after_record=True)` (exists) to simulate "Anchor completed, we timed out".

- [ ] **Step 1:** Failing tests: `test_get_transfer_parses_parties` (Task 0 capture); `test_get_transfer_unknown_returns_none`; `test_send_unknown_only_after_create` (lookup ok, create 503, lookup 503 -> `AnchorSendUnknown`; first lookup 503 -> plain `AnchorUnavailable`, create never called); `test_start_attempt_skips_old_lookups`; `test_completed_after_timeout_found_by_reference` (fake `after_record`); `test_frozen_source_failed`; `test_transfer_body_never_logged`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus the existing `tests/integrations/test_anchor_client*.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): transfer fetch with parties and an explicit unknown send outcome`.

### Task 3: `AnchorMoneyService`: debit, stage credit, settle

**Files:**
- Create: `app/services/anchor_money_service.py`, `app/services/anchor_master.py` (L14 cached Master id)
- Modify: `app/services/wallet_service.py` (`debit(..., idempotency_key: str | None = None, commit: bool = True)`; reserve the key in `wallet_credit_keys` exactly like `credit`; defaults keep every caller unchanged; a public `projected_cap_headroom(user_id)` helper replacing the private `_resolve_cap` import in `anchor_inbound_service._ensure_wallet`), `app/services/transaction_service.py` (`create_refund(..., status=TransactionStatus.success)` parameter, default unchanged)
- Test: `tests/services/test_anchor_money_service.py`, `tests/services/test_wallet_service_debit_key.py`

**Interfaces:**
- `class AnchorMoneyService(db: Session, client, redis)`:
  - `def uses_anchor(user_id) -> bool` (L1: wallet provider `anchor`).
  - `def guard_enabled() -> None`: raises `PaymentsUnavailable` when `ANCHOR_ENABLED` is off or `anchor_money_out_enabled` is false.
  - `async def debit_for_purchase(tx: Transaction) -> DebitResult` (L5, L6, L15). Outcomes: `completed` (mirror debited, Payment written, tx `processing`, committed), `failed(code)` (tx `failed`, committed, nothing moved), `unknown` (tx `pending`, row `sending`, committed). Holds no DB row lock across the Anchor call; the wallet row lock is taken only for the mirror write after `COMPLETED`.
  - `def stage_credit(*, user_id, tx: Transaction, purpose: BookPurpose, amount: Decimal) -> AnchorBookTransfer` (L7): adds the outbox row `queued`, `base_reference=f"{tx.reference}-C"`, registers its id on `db.info["anchor_outbox"]`; **does not commit**. A module-level SQLAlchemy `after_commit` listener enqueues `send_anchor_book_transfer.delay(id)` for each registered id, then clears the list (and `after_rollback` clears it).
  - `def stage_debit(...)` for clawbacks (same, `-D`, sent by the worker).
  - `async def settle(row_id) -> SettleOutcome` (the only place that finishes a row): claims the row (`SELECT ... FOR UPDATE SKIP LOCKED`, set `status=sending`, commit, release), sends or looks up via `send_book_transfer_safely(start_attempt=row.last_attempt or 1, max_attempts=1)`, then in one commit: for `credit` + `COMPLETED`, `WalletService.credit(LOCK, idempotency_key=f"anchor_bk:{id}", commit=False)`, Payment, tx `success`, row `completed`, then dispatches the purpose's notification after commit; for `debit` rows of purpose `purchase` found `COMPLETED` late, mirror debit with key, row `late_completed`, original tx `failed` reason `anchor_debit_late`, then `stage_credit(refund)` (L6); for `FAILED`, schedule `next_attempt_at` per L8 (credit) or finish as `failed` (debit); on `AnchorUnavailable`/`AnchorSendUnknown`, leave `sending` with backoff.
  - `async def apply_external_credit(transfer: TransferResult) -> SettleOutcome` (L12): requires `COMPLETED`, source == Master, destination maps to an `AnchorAccount`; creates `wallet_funding` tx (`meta.funding_channel = "anchor_book"`, `anchor_transfer_id`), Payment `anchor_bk:<id>`, credit LOCK with key `anchor_bk:<id>`, one commit, then the existing `anchor_money_received` push with sender "Timpbills".
- Every write path checks `wallet_credit_keys` for `anchor_bk:<id>` before staging (phase 3 ruling P1: the collision branch in `WalletService.credit` rolls back the whole session).

- [ ] **Step 1:** Failing tests (FakeAnchorClient, SQLite, fakeredis): `test_debit_completed_mirrors_once_and_marks_processing`; `test_debit_insufficient_mirror_no_anchor_call`; `test_debit_anchor_insufficient_but_mirror_enough_logs_error_and_422_code`; `test_debit_frozen_account_code`; `test_debit_unknown_leaves_pending_no_mirror_change`; `test_debit_never_sent_is_failed_503_code`; `test_debit_lock_busy_tx_in_flight`; `test_stage_credit_does_not_commit_and_enqueues_after_commit_only`; `test_rollback_does_not_enqueue`; `test_settle_credit_completed_once` (two `settle` calls, one credit); `test_settle_credit_failed_reschedules_with_next_attempt_reference`; `test_settle_credit_over_cap_locks`; `test_settle_late_debit_refunds`; `test_settle_absent_debit_after_2_min_fails_without_refund`; `test_external_credit_requires_master_source`; `test_external_credit_and_settle_share_key` (cannot double credit); `test_kill_switch_raises_payments_unavailable`; `test_master_id_cached_and_unique`; `test_debit_key_collision_no_double_debit`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/services/test_wallet_service*.py`, `tests/services/test_transaction_service*.py`, `tests/services/test_anchor_inbound_service.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): money service for book transfer debits, staged credits and settlement`.
- [ ] **Step 6:** Opus review (money path). Fix findings before Task 4.

### Task 4: Purchases on Anchor (bills, intl airtime, education, Showmax, gift cards)

**Files:**
- Modify: `app/services/bill_service.py` (`_execute_bill` steps 2 and 3 branch on `uses_anchor`; `_refund_and_credit` branches to `stage_credit`; `apply_provider_result` unchanged otherwise), `app/api/v1/endpoints/bills.py` and `gift_cards.py` (map `PaymentsUnavailable` 503, `AccountFrozen` 403, `PaymentDeclined` 422 with the copy below; existing `InsufficientBalance` 422 unchanged), `app/api/deps.py` (inject `AnchorMoneyService`)
- Test: `tests/services/test_bill_service_anchor.py`, `tests/api/test_bills_anchor.py`, `tests/api/test_gift_cards_anchor.py`

**Behaviour:** For an `anchor` wallet: `guard_enabled()` -> tx created (as today) -> spend-lock -> `debit_for_purchase(tx)`; only `completed` continues to `provider_fn` exactly as today; `failed` re-raises the mapped error; `unknown` returns the pending placeholder (no provider call). Everything after the provider call (row lock, `apply_provider_result`, webhooks, `reconcile_pending_bills`) is unchanged except that refunds go through `stage_credit` (Task 5). The gift card Redis lock stays; the per-user money lock is taken inside `debit_for_purchase`.

**Copy (exact, no dashes):** 503 `PAYMENTS_UNAVAILABLE` "Payments are paused for a moment. No money left your account. Please try again shortly." 403 `ACCOUNT_FROZEN` "Your account is on hold. Please contact support." 422 `PAYMENT_DECLINED` "This payment could not go through. No money left your account."

- [ ] **Step 1:** Failing tests: `test_anchor_airtime_success_moves_money_then_calls_vtpass` (fake balance user -100 kobo x amount, Master +, mirror equal, provider called once, tx `success`, Payment `anchor_bk:*`); `test_anchor_debit_failed_provider_never_called`; `test_anchor_unknown_provider_never_called_pending_returned`; `test_crash_after_anchor_completed_settles_once` (fake `after_record` + simulated crash before mirror; sweep settles; tx failed and refunded; VTPass never called); `test_gift_card_anchor_debit_before_sogo`; `test_intl_airtime_fee_included_in_debit`; `test_paystack_wallet_path_unchanged` (Payment provider `wallet`, no Anchor calls); `test_kill_switch_503_no_tx_debit`; endpoint tests for the three new error codes and exact copy; `test_no_dashes_in_new_copy`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/services/test_bill_service.py`, `tests/api/test_bills*.py` and `tests/services/test_gift_card*.py` that exist (named files only). Expected: PASS.
- [ ] **Step 5:** Commit `feat(bills): pay bills and gift cards from the Anchor account by book transfer`.
- [ ] **Step 6:** Opus review.

### Task 5: Refunds and rewards on Anchor

**Files:**
- Modify: `app/services/bill_service.py` (`_refund_and_credit`), `app/services/gift_card_service.py` (`GiftCardFinaliser._stage_refund`), `app/api/v1/endpoints/admin.py` (`admin_trigger_refund`), `app/api/v1/endpoints/webhooks.py` and `app/workers/tasks/reconcile_tasks.py` (Paystack refund branches: route through the helper so an `anchor` wallet never gets a bare mirror credit), `app/services/referral_service.py`, `app/workers/tasks/referral_tasks.py` (L9, L10), `app/services/notification_service.py` (refund push for anchor sent from `settle`; reward push copy)
- Create: `app/services/refund_router.py` (`credit_refund(db, *, original_tx, amount, reason) -> Transaction`: creates the refund row via `create_refund`; if it was created, anchor wallets -> `create_refund(status=processing)` + `stage_credit(purpose=refund)`, paystack wallets -> today's `WalletService.credit`; returns the refund row; one place for all six call sites)
- Test: `tests/services/test_refund_router.py`, `tests/services/test_referral_anchor.py`, `tests/workers/test_referral_clawback_anchor.py`, extend `tests/services/test_gift_card_finaliser*.py`

**Behaviour:** Refund rows for anchor wallets are `processing` until `settle` marks them `success`; the failure push ("Your ₦X is back in your wallet.") is sent by `settle`, not at failure time. Rewards for anchor wallets: `reward` tx (`processing`) + `stage_credit(purpose=reward)`; referral row goes `credited` when staged (the money is owed and durable), reward push after `settle`. Clawback: `reward_clawback` tx + `stage_debit`; the sweep sends it; Anchor `INSUFFICIENT_BALANCE` -> tx `failed`, referral stays `clawback_pending` (as today).

**Reward copy (exact):** push title "Referral reward", body "₦{amount} referral reward is in your account."

- [ ] **Step 1:** Failing tests: `test_refund_race_one_transfer` (sync failure + VTPass webhook + reconcile all refund one tx: one refund row, one outbox row, one transfer, one credit); `test_partial_shortfall_refund_amount`; `test_refund_row_processing_until_settled`; `test_refund_push_after_settle_only`; `test_refund_survives_master_insufficient_then_completes` (fake Master balance 0, five sweeps, ERROR logged once, then Master funded, one credit); `test_admin_manual_refund_anchor_wallet_stages`; `test_gift_card_failed_refund_stages_in_finaliser_commit`; `test_paystack_refund_branch_on_anchor_wallet_never_bare_credit`; `test_reward_creates_tx_and_stages`; `test_reward_cap_precheck_counts_queued_credits`; `test_clawback_insufficient_defers`; `test_paystack_wallet_referral_unchanged`.
- [ ] **Step 2 to 4:** Run (FAIL), implement, run (PASS) plus the existing referral and gift card finaliser test files.
- [ ] **Step 5:** Commit `feat(anchor): refunds and referral rewards booked back from Master and retried until they land`.
- [ ] **Step 6:** Opus review.

### Task 6: `book.transfer.*` webhook, outbox sweep, ₦500 script

**Files:**
- Modify: `app/services/anchor_events.py` (`handle_book_transfer`, register `book.transfer.successful`/`.failed`, add to `ANCHOR_MONEY_EVENT_TYPES`), `app/api/v1/endpoints/webhooks.py` (handler registry), `app/workers/tasks/anchor_tasks.py` (`send_anchor_book_transfer(row_id)`, `settle_anchor_book_transfers()`), `app/workers/celery_app.py` (beat every minute)
- Create: `scripts/apply_anchor_book_transfer.py` (argument: a transfer id; dry run prints direction, kobo, matched or not, the action it would take; `--apply` calls `apply_external_credit`; refuses anything but `COMPLETED` Master to an active account of ours; idempotent)
- Test: `tests/api/test_webhooks_anchor_book.py`, `tests/workers/test_anchor_book_sweep.py`, `tests/scripts/test_apply_anchor_book_transfer.py`

**Behaviour (L11):** handler as described; `not found` or `PENDING` -> `InboundNotReady` (stays replayable); matched row -> `await settle(row.id)` result staged with `processed` (settle commits its own work; the dispatcher then marks the event processed; document that the money commit is keyed and idempotent so a crash between the two only replays a no-op). Sweep: rows `queued`/`sending` with `next_attempt_at <= now` (or null and older than 30 s), oldest first, limit 100, each in its own session, gated on `ANCHOR_ENABLED`; the L8 alert. `transaction.created` for book transactions stays ignored by phase 3's handler (one extra fetch per movement; accepted).

- [ ] **Step 1:** Failing tests: `test_book_successful_settles_matched_credit`; `test_book_successful_for_completed_row_is_noop`; `test_book_event_unmatched_master_to_user_external_credit`; `test_book_event_unmatched_user_source_alerts_no_money`; `test_book_event_pending_stays_replayable`; `test_book_initiated_stored_no_money`; `test_webhook_and_sweep_race_one_credit`; `test_sweep_backoff_and_alert_once_per_hour`; `test_sweep_gated_on_flag`; `test_script_dry_run_writes_nothing`; `test_script_apply_once_then_already_applied`.
- [ ] **Step 2 to 4:** Run (FAIL), implement, run (PASS) plus `tests/api/test_webhooks_anchor*.py`, `tests/workers/test_anchor_replay.py`.
- [ ] **Step 5:** Commit `feat(anchor): book transfer webhooks, outbox sweep and confirmed external credits`.
- [ ] **Step 6:** Opus review.

### Task 7: Card top-up off for Anchor wallets; reconciler in-flight skip; admin

**Files:**
- Modify: `app/api/v1/endpoints/wallet.py` (`POST /wallet/fund` 409 for `anchor` before idempotency acquire; `GET /wallet` adds `provider`, `card_funding_enabled`), `app/schemas/wallet.py`, `app/api/v1/endpoints/webhooks.py` + `app/workers/tasks/reconcile_tasks.py` + `app/services/admin_service.py` requery (L2 guard: `wallet_funding` success for an `anchor` wallet is flagged, never credited), `app/services/anchor_reconcile_service.py` (L13), `app/api/v1/endpoints/admin.py` + `app/services/admin_service.py` (`GET /api/v1/admin/anchor/book-transfers?status=&min_attempts=` paged; `POST /api/v1/admin/anchor/book-transfers/{id}/retry` sets `next_attempt_at=now` for `queued`/`sending` credit rows only, 409 `BOOK_TRANSFER_NOT_RETRYABLE` otherwise; admin user detail `anchor` block gains `in_flight_transfers`)
- Test: `tests/api/test_wallet_fund_anchor.py`, `tests/api/test_webhooks_paystack_anchor_wallet.py`, `tests/services/test_anchor_reconcile_in_flight.py`, `tests/api/test_admin_anchor_book_transfers.py`

**Copy (exact):** 409 `CARD_FUNDING_UNAVAILABLE` "Card top up is not available on your account. Add money by bank transfer to your Timpbills account number."

- [ ] **Step 1:** Failing tests: `test_fund_anchor_wallet_409_no_paystack_call_no_tx`; `test_fund_paystack_wallet_unchanged`; `test_get_wallet_reports_provider_and_card_flag`; `test_charge_success_on_anchor_wallet_flagged_not_credited` (webhook, reconcile and admin requery paths); `test_reconcile_skips_account_with_sending_row`; `test_reconcile_no_overcredit_alarm_mid_purchase`; admin list/retry/409/auth tests.
- [ ] **Step 2 to 4:** Run (FAIL), implement, run (PASS) plus `tests/services/test_anchor_reconcile_service.py`, `tests/api/test_wallet*.py` (named files).
- [ ] **Step 5:** Commit `feat(wallet): no card top up for Anchor wallets; reconcile skips in-flight movements; admin outbox list`.
- [ ] **Step 6:** Opus review (the Paystack guard is a money path).

### Task 8: Backend PR, Opus whole-diff review, SOP and checklist

- [ ] **Step 1:** Local checks (Global Constraints). Push `feature/anchor-phase4-money-out`, open PR to `develop` (body: summary, L1 to L16, open questions, test list, "prod flag stays off", rollback; no attribution). One Opus review of the whole diff; fix; CI green on the pushed head. Report to the lead with the PR link; do not merge.
- [ ] **Step 2:** SOP `docs/sop/2026-12-0x-anchor-phase4-money-out.md`: what/why/how/files; operate: the kill switch `anchor_money_out_enabled`, the outbox admin list and retry, the ₦500 script, alerts (`anchor_book_credit_stuck`, `anchor_book_unmatched`, `anchor_mirror_above_available`, `card_funding_on_anchor_wallet`), Master float; roll back (below). Update the phase 3 SOPs (card top-up note in the overcredit section, spec 5.9 superseded) and the checklist (phase 4 items, open L3).

### Task 9 (mobile): card funding off for Anchor wallets

**Files (under `timpbills/`):**
- Modify: `lib/features/wallet/data/dto/wallet_response.dart` (`provider` default `"paystack"`, `cardFundingEnabled` default `true`, so an older backend keeps today's UI), `lib/core/widgets/inputs/payment_method_sheet.dart` (`cardFundingEnabled` param; when false and the wallet is short, replace the card row with an "Add money by bank transfer" row), `lib/features/wallet/presentation/pages/fund_wallet_page.dart` (when false: account section only, no amount entry, no "Continue to pay", no auto Paystack; `?shortfall=` shows the shortfall line; a 409 `CARD_FUNDING_UNAVAILABLE` refreshes the wallet and shows the account), the six `PaymentMethodSheet.show` call sites (cable, airtime, intl airtime, data, education, electricity) pass the flag and, for the new row, open the add-money sheet (no `PendingBillIntent` set), `lib/features/gift_cards/presentation/pages/gift_card_brand_page.dart` (unchanged route; the fund page handles it)
- Create: `lib/features/wallet/presentation/widgets/add_money_sheet.dart` (full-width sheet: shortfall line, `BankAccountDetails`, copy and share)
- Test: `test/core/widgets/payment_method_sheet_test.dart`, `test/features/wallet/fund_wallet_page_test.dart` (extend), `test/features/wallet/add_money_sheet_test.dart`, `test/features/wallet/wallet_response_dto_test.dart`

**Copy (exact, no dashes):** sheet row title "Add money by bank transfer", subtitle "Transfer to your Timpbills account, then pay". Add-money sheet title "Add money", body "You need ₦{shortfall} more for this payment. Transfer it from any bank app to your account below. Your balance updates as soon as it lands." Fund page with shortfall: "You need ₦{shortfall} more. Transfer it to your account below."

- [ ] Steps: failing widget tests (flag false: no card row, bank row opens the sheet with the right shortfall; flag true: today's UI; fund page hides the amount form and never calls `/wallet/fund`; 409 handled; DTO defaults) -> FAIL -> implement -> PASS -> `flutter analyze` -> headless renders checked by eye -> commit `feat(wallet): add money by bank transfer instead of card on Anchor accounts`.

### Task 10 (mobile): history, receipts and errors for money out

**Files:** Modify `lib/features/transactions/domain/tx_display.dart` (`reward` is a credit titled "Referral reward"; `reward_clawback` a debit titled "Referral reward reversed"; `wallet_funding` with `funding_channel == "anchor_book"` titled "Money received from Timpbills"; a `refund` in `processing` shows "Refund in progress"), `lib/features/transactions/presentation/widgets/shared/tx_detail_components.dart` (payment method "Timpbills balance" when `meta.paid_from == "anchor"`; the backend sets that meta key in Task 4), `lib/core/widgets/payment/vtpass_failure_kind.dart` or the shared API error mapper (`PAYMENTS_UNAVAILABLE`, `ACCOUNT_FROZEN`, `PAYMENT_DECLINED` show the server message); Test: extend `test/features/transactions/tx_display_test.dart`, the detail and error-mapping tests.

- [ ] Steps: failing tests (fixtures copied from Task 4/5 responses) -> FAIL -> implement -> PASS -> commit `feat(transactions): rewards, refunds in progress and Anchor payment labels`.
- [ ] Final: push `main` after the backend PR is open; staging APK only when the lead asks; SOP `timpbills/docs/sop/2026-12-0x-anchor-money-out-app.md` + checklist ticks; report to the lead (about 15 lines + ledger `timp/docs/ledgers/2026-12-04-anchor-phase4-money-out/`).

### Task 11: Staging live journey, captures and FE guide (after the lead merges on Adebayo's word)

- [ ] **Step 1:** Confirm staging is on the merge commit; test user 1 wallet `anchor`, Anchor balance and mirror (expected: mirror ₦500 below Anchor, drift `ecf375be` open).
- [ ] **Step 2 (Adebayo's go, open question 2):** `scripts/apply_anchor_book_transfer.py <id>` dry run, then `--apply`. Capture the tx, `GET /wallet` before/after, the next reconcile pass clearing the drift.
- [ ] **Step 3:** Captures to `docs/fe-integration-captures/anchor-phase4-staging/` (placeholders for names, NUBANs, tokens): `GET /wallet` (new fields); `POST /wallet/fund` 409; one ₦100 airtime success (request, response, tx detail, Payment provider, outbox row, Anchor balance after); one forced VTPass failure using the VTPass sandbox failure number (refund row `processing` then `success`, push in `notification_logs`); 422 `INSUFFICIENT_BALANCE`; one gift card purchase on Sogo sandbox; the `book.transfer.*` `webhook_events` rows (scrubbed); the reconcile log showing `matched`.
- [ ] **Step 4:** `docs/fe-integration-guide-anchor-money-out.md` from those captures only: what changed for the FE (no card for `anchor`, add-money flow), every endpoint touched with real bodies, all new error shapes with exact strings, field traps (`card_funding_enabled` absent on old backends; refund rows can be `processing`; `reward` types; `paid_from`), UX rules (refund in progress copy; never offer card when the flag is false), verification table. Mark **not verified live** with reasons: `PAYMENTS_UNAVAILABLE` and the unknown-outcome path (need Anchor down; unit tested), `ACCOUNT_FROZEN` (needs freezing a real test user; only with Adebayo's yes), rewards and clawbacks (need a full referral journey; simulate via the local test client if approved, as phase 3's admin capture), stuck-refund alert. PR on `docs/anchor-phase4-fe-guide` to `develop`.

### Task 12: Device smoke (Adebayo, staging APK, Android phone)

1. Sign in as test user 1. Home balance shows the ₦500 from the earlier dashboard transfer; history has "Money received from Timpbills".
2. Open Fund balance: only your Timpbills account number and the copy and share buttons; no amount box, no card.
3. Buy ₦100 airtime from your balance. Success screen; balance goes down by ₦100; receipt says "Timpbills balance".
4. Buy airtime with the failure test number the builder gives you. You see it fail, then within about a minute a "refund" push; the balance is back; history shows the refund.
5. Start a purchase bigger than your balance. The payment sheet offers "Add money by bank transfer" (no card). Tap it: your account number and the amount you are short.
6. Buy a small gift card (Sogo sandbox). It completes as before.
7. Tap Pay twice quickly on one airtime purchase: only one charge in history.
8. Lead checks: no open drift for user 1, no stuck outbox rows.
Pass = all eight. Production stays off (L16).

## Migrations

One: `202612040001_anchor_money_out.py` (Task 1): table `anchor_book_transfers`; `tx_type_enum` gains `reward`, `reward_clawback` (autocommit, irreversible on downgrade, noted). No data migration. No env changes (kill switch is an app setting row, default true when absent).

## Rollout

1. PR to `develop` -> CD deploys staging -> Task 11 -> Task 12.
2. Mobile release carrying Tasks 9 and 10 to both stores (needed before prod, L16).
3. Production gate (L16): live ₦10,000 inbound, one live ₦100 bill and one forced refund on a staff account, Anchor per-account limit raised, Master float funded, app release live. Then Adebayo flips `ANCHOR_ENABLED` in prod himself.

## Rollback

- **Stop purchases without a deploy:** set app setting `anchor_money_out_enabled = false` (anchor wallets get 503, the outbox keeps draining owed refunds).
- **Code rollback:** first drain the outbox (admin list shows zero `queued`/`sending` rows, or every owed credit is listed for manual handling), then revert the PR. Do not downgrade the migration while rows exist. Completed movements stay: they are correct ledger entries with unique keys.
- Paystack wallets are untouched by every step.

## Risks

| Risk | Mitigation |
|---|---|
| Anchor slow or down: purchases pause (approach A) | 503 with "No money left your account" copy; kill switch; reconciler drift |
| Master runs short, refunds and rewards queue | Retry forever + hourly alert + existing Master low-float alert; user sees refund in progress |
| An unknown debit outcome confuses the user (pending, then failed and refunded) | Sweep resolves within about 2 minutes; refund push; FE guide copy |
| Book transfer webhooks not delivered to staging (seen 2026-12-03) | Not needed for correctness: sync response + outbox sweep confirm by reference; webhook only speeds up settlement and catches dashboard transfers |
| Anchor per-account debit limits reject large bills with an undocumented reason | Mapped to `PAYMENT_DECLINED`, reason logged; Task 0 probes; Adebayo raises the limit before prod |
| Old app versions offer card top-up to Anchor users | 409 with clear copy; prod waits for the app release (L16); phase 7 minimum version gate |
| `transaction.created` fires for every book movement (one extra Anchor GET each) | Accepted; phase 3 handler ignores non-settlement transactions |
| Unmatched dashboard transfers credited automatically (L12) | Only Master as source, only `COMPLETED`, keyed on the transfer id; Adebayo confirms the policy |

## Surprises found in the code (for the lead)

1. **Referral rewards and clawbacks have no transaction rows** (`referral_service.py:220,239,327`, `referral_tasks.py:160,243,252,256` call `WalletService.credit`/`debit` directly): no history line and no reference today. Hence L10.
2. **Refund credits use the default `OverCapPolicy.RAISE`** (`bill_service.py:1697`, `gift_card_service.py:320`, `admin.py:186`): a refund that crosses the user's tier cap raises `KycCapExceeded` instead of landing. Hence L9 for Anchor; the legacy behaviour is left alone (follow-up).
3. **`WalletService.debit` commits immediately and has no idempotency key** (`wallet_service.py:178`); Task 3 adds an opt-in key and `commit=False`.
4. **The card-funded bill detour covers six pages, not four** (education and intl airtime use `onCardConfirm` too), and gift cards route short users to the Fund page.
5. **Spec 5.9 (keep card top-ups, book Master to user) and the card floor in 5.10 are superseded** by Adebayo's no-card decision; spec D4 (no-BVN users pay by card) conflicts with it (L3).
6. Spec 5.7 and the handoff still say book transfers may have no sandbox webhook; the 2026-12-03 evidence shows the sandbox **does** emit `book.transfer.initiated/successful` (pointer only), but none reached staging yet.

## Follow-ups (out of phase 4)

- Phase 7: L3 decision executed (delete card rail and PendingBillIntent if A); minimum app version; Paystack wallet migration.
- Phase 6: fee to REVENUE, `levy` rows, outbound limits.
- Legacy refunds over cap (surprise 2) for Paystack wallets.
- Admin console UI (marketing repo) for the outbox list and retry.
- If Task 0 finds a per-account transfer list, add book transfers to the reconciler backstop.
