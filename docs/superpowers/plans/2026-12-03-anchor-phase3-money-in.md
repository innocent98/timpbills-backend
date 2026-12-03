# Anchor BaaS Phase 3: Money In, Wallet Mirror and Reconciliation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Money sent from any bank to a user's Anchor (Providus) account number lands in their Timpbills wallet within seconds, exactly once, with sender name and bank on the receipt and a push + email; a reconciliation job proves `wallets.balance` equals Anchor's available balance and puts any gap on an admin list with an alert, never correcting money by itself.

**Architecture:** The `nip.inbound.completed` webhook is only a pointer. One service, `AnchorInboundService.apply(inbound_transfer_id, source=...)`, fetches the inbound transfer from Anchor with our key, and only if it is `COMPLETED` and lands on a known account does it write the funding transaction, an `anchor` Payment row and the wallet credit in one DB commit, keyed by the Anchor inbound transfer id. The webhook, a replay sweep for `processed=false` rows, and the reconciler's backstop all call that same service. The reconciler compares `GET /accounts/balance/{id}` available balance with the mirror for users whose wallet provider is `anchor`, applies missed inbound transfers it can confirm, and records whatever gap remains as a drift row (admin list + Sentry alert).

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Celery beat (`asyncio.run` inside tasks with `shutdown_http()` in `finally`, as `anchor_tasks.py`), httpx via `app/integrations/anchor/`, pytest. Flutter: Riverpod, freezed, Dio, firebase_messaging.

**Spec:** `/Users/adebayovictor/Documents/mobile/timp/docs/specs/2026-12-01-anchor-baas-design.md` (sections 2 anti-goals, 4, 5.1, 5.3, 5.7, 5.8, 5.10, 8, 9, 10 phase 3, 12). Evidence: `timp/docs/research/2026-12-01-anchor-api-notes.md` §3 Balance, §4 Money in, §10 Webhooks; captures `timp/docs/research/anchor-sandbox-captures/2026-12-03-phase3/` (this plan's Task 0, cite as `[p3 NN]`), phase 1 SOP `docs/sop/2026-12-01-anchor-phase1-foundations.md` (Follow-ups: the money-handler obligation), phase 2 plan and ledger `timp/docs/ledgers/2026-12-02-anchor-phase2-accounts/progress.md`.

## Lead's calls in this plan (Adebayo to confirm with the plan)

| # | Call | Why |
|---|---|---|
| L1 | **Idempotency key = the Anchor inbound transfer id** (`...-anc_inb_trsf`), enforced twice inside the one commit that credits: `payments.provider_reference = "anchor:<id>"` (already unique) and `wallet_credit_keys.key = "anchor_in:<id>"` (already unique). The webhook event id dedupe (`anchor:<event id>`) only saves work; it is never the money guard. | Two different events (`completed` delivered twice, a resend, the reconciler) can point at one transfer; only the transfer id is the same across all of them. No new unique column needed. |
| L2 | Carry-in 1 is met by the **replay** model: the receiver keeps commit-then-dispatch, the money handler stages tx + payment + credit + `processed=true` and the dispatcher commits them once; a redelivery of an unprocessed row reprocesses it (today it returns `deduped`, a bug for money); a 2-minute sweep replays `processed=false` money events (max 10 attempts, then a Sentry error). | Holding an uncommitted insert across the Anchor confirm-fetch does not remove the need for replay (a crash still loses it, and Anchor's retry count is 5 or 26 depending on the doc page). |
| L3 | **The payload is a pointer only.** Amount, status, account and sender come only from `GET /inbound-transfers/{id}` [p3 18]. Credit only when `status == "COMPLETED"`, `type == "InboundNIPTransfer"` (`SandboxFundingTransfer` accepted only when `ANCHOR_BASE_URL` is the sandbox host), and `relationships.account` matches an `anchor_accounts.deposit_account_id`. Sender IP allow-list `ANCHOR_WEBHOOK_ALLOWED_IPS` (default `18.133.55.102`) checked on the proxy-resolved client IP before the body is parsed: other IPs get 403. The app refuses to start in production with an empty list. | Carry-in 2. A forged event with a stolen 10-char token can at most make us fetch a transfer that does not exist (412 [p3 05]) or is not ours. If Anchor adds a sender IP, deliveries fail and the reconciler backstop still credits. |
| L4 | **The reconciler may credit, but only a specific confirmed transfer**: when the balance is higher than the mirror it lists `GET /inbound-transfers?accountId=` [p3 04, 21] and applies each `COMPLETED` inbound older than 5 minutes that has no payment row, through L3's service (own tx row, receipt, notification). It never writes a difference, never debits, never touches `wallets.balance` directly. | Carry-in 3 (backstop) and 4 (no silent correction): every credit is one real, confirmed Anchor transfer with its own audit trail. |
| L5 | Reconcile **every 5 minutes, up to 100 accounts per pass**, round-robin by `anchor_accounts.reconciled_at` (nulls first), only wallets with `provider = anchor`. Compare `availableBalance` (ledger minus holds [p3 08]) with `wallets.balance × 100`. A gap opens a drift row as `suspect` (no alert); the same user still off on the next pass becomes `open` and logs `anchor_drift_open` at ERROR (Sentry). A pass that matches marks it `cleared`. The `/transactions` listing is **not** used: it stayed stale for minutes in the sandbox [p3 12, 20]. | One pass mismatch can be a webhook in flight; two in a row is real. 1,200 accounts/hour covers current scale; revisit when users grow. |
| L6 | New column **`wallets.provider`** (`paystack` default, `anchor`). It flips to `anchor` when the Anchor account becomes `active` **and** the wallet balance is 0.00 **and** the user has no `active` Paystack virtual account; otherwise it stays `paystack` until phase 7 moves the balance. Money landing on an Anchor account is credited whatever the provider (it cannot be refused); only `anchor` wallets are reconciled (a `paystack` wallet with Anchor money is mixed by design). Paystack DVA credits and card funding paths are untouched. | Carry-in 5. Phase 7 must migrate `wallets.balance − Anchor available` for mixed users (recorded in SOP follow-ups). |
| L7 | **Production `ANCHOR_ENABLED` stays off until phase 4 has also passed device smoke**, not only phase 3. In phase 3 bills, card top-ups, refunds and rewards still move only the mirror: an `anchor` user who receives ₦10,000 and pays a ₦10,000 bill leaves the ₦10,000 in their Anchor account while we pay VTPass from company funds. On staging those show up on the drift list; that is expected and proves the list works. | Carry-in 6. Phase 2's L6 said "off until phase 3"; this tightens it. |
| L8 | Inbound fees and stamp duty: **credit exactly the fetched `amount`**; no levy row in phase 3. A live levy on credits of ₦10,000 and above would show as a ₦50 drift (flagged, never auto-corrected). A live ₦10,000 inbound test (spec section 12) happens before prod is enabled, and the levy row is built from that capture (phase 6 owns the `levy` type). | Sandbox has no fees [p3 README]; building a levy writer blind would guess a field name. |
| L9 | Over cap: `OverCapPolicy.LOCK` as the DVA path today (spec 5.3). | Landed money is never refused. |
| L10 | New notification event **`anchor_money_received`** (push + email, category `transaction_alerts`): push title "Money received", body "₦5,000.00 from John Doe Smith. New balance ₦12,000.00." The account-opened push and email now say receiving works (carry-in 7): "Your Timpbills account is ready. Account number {n}, Providus Bank. Share it to receive money from any bank." | Distinct copy from card funding ("Wallet funded"); push data carries `event` and `reference` so a tap opens the receipt. |
| L11 | Sender data kept on the tx `meta` (returned to the app): `funding_channel: "anchor_nip"`, `sender_name`, `sender_bank`, `sender_account_masked` (`"****6666"`, last 4 only), `session_id`, `narration` (passed through `redact_digits`), `anchor_inbound_id`. The full sender account number is never stored. | Enough for a receipt and a dispute (session id), nothing more. |
| L12 | Master low-float alert in the reconcile pass (spec 5.10 "alert"): read Master balance once per pass; if below app setting `anchor_master_float_alert_naira` (default 50,000), log `anchor_master_low` at ERROR on the passes that start in minute 0 to 4 of the hour (at most hourly, no new state). The hard floor that refuses card top-ups belongs to phase 4. | Cheap now; the refusal needs phase 4's Master-funded credits. |
| L13 | App: the Fund wallet "Bank transfer" option shows the Anchor account when `GET /account/bank` is `active` (Paystack DVA otherwise). Balance and history refresh on a foreground push of `anchor_money_received`/`wallet_funded` and on app resume (at most once per 30 s); tapping the push opens the receipt. | Receiving must be findable from the place users already look. |
| L14 | `GET /account/bank` gains `receiving_enabled: bool` (status `active`). No `/wallet` change. | App shows receive copy without inferring it from status strings. |

## Open questions for Adebayo (kept few)

1. **Prod gate (L7):** OK that production `ANCHOR_ENABLED` waits for phase 4's device smoke and one live ₦10,000 inbound test (L8), instead of switching on after phase 3?
2. **Two dashboard clicks we cannot do from code:** Anchor refuses sandbox inbound simulation with an API key ("requires a signed-in bearer user") [p3 06]. Please, in the sandbox dashboard: (a) now, Simulate Transfer ₦500 into account number ending **9098** (our probe account), then on that event press Resend once; (b) at Task 13, Simulate Transfer ₦500 and ₦15,000 into staging test user 1's account and Resend one event. Is that fine?

## Global Constraints

- Backend branch `feature/anchor-phase3-money-in` off `origin/develop` (`7d9c290` or newer), in a worktree under `timp/.worktrees/anchor-phase3`; one PR to `develop`; never merge (the lead merges on Adebayo's own "merge #N"). First commit on the branch: this plan (phase 2's plan was committed on its feature branch the same way). No `claude/` branch names.
- Mobile: commits to `main` in `/Users/adebayovictor/Documents/mobile/timp/timpbills`, after the backend PR is open. Pull `main` first; the working tree carries uncommitted `*.g.dart` churn that is not ours: never commit it, never stash or reset it.
- No AI attribution anywhere: no Co-Authored-By, no "Generated with", no session links, in commits, PR bodies or comments.
- Local checks only: backend `poetry run ruff check app tests`, `poetry run ruff format --check app tests`, `poetry run mypy app`, plus the touched test files (`.venv/bin/pytest <files> --no-cov -q` with the CI env block); Alembic single head + upgrade/downgrade round trip on a scratch Postgres. Mobile `flutter analyze`, `dart format --set-exit-if-changed` on touched files, touched test files. Never the full suite, a shard, e2e or coverage on this Mac; CI runs the rest. Remove scratch containers when done.
- Never the Android emulator. UI is eyeballed via headless PNG renders (golden-style `flutter test` screenshots) or ONE iOS simulator.
- Design-system components only (`AppText`, `AppButton`, `BrandTextField`, `context.semantic`); full-width bottom sheets; no em or en dashes in any user-facing copy (push, email, app).
- Never print, log, store or return secrets or PII: `ANCHOR_API_KEY`, webhook token, BVN/NIN, full sender account numbers, OTPs. Anchor bodies are never logged; log type, ids and outcome only. Adebayo edits env secrets himself.
- Amounts: Anchor sends integer kobo; convert with `Decimal(kobo) / 100` only, never floats.
- Docs each phase: SOP `docs/sop/2026-12-0x-anchor-phase3-money-in.md`, ticks in `docs/checklist/master-build-checklist.md`, FE guide `docs/fe-integration-guide-anchor-money-in.md` from live staging captures.
- Reviews: Sonnet implements and runs per-task reviews; **per-task Opus review for Tasks 3, 4 and 5** (money path); one Opus whole-diff review before the PR. At most 2 to 3 agents at once.

## Review Focus

1. The same inbound transfer arrives as two different event ids (a `completed` plus a dashboard Resend, or the webhook racing the reconciler): exactly one credit, one tx row, one notification (Task 3 `test_two_events_same_transfer_credit_once`, Task 5 `test_reconcile_and_webhook_race_credits_once`).
2. The handler fails after the event row is committed (Anchor fetch times out, DB error): the next delivery or the replay sweep credits it; nothing returns `deduped` for an unprocessed row (Task 4 `test_redelivery_of_unprocessed_row_reprocesses`, `test_replay_sweep_credits_after_fetch_timeout`).
3. A validly signed event from the right IP names a transfer that is `PENDING`, belongs to another account, is of an unexpected type, or does not exist (412): no credit, row stays replayable only where a later state could change (Task 3 tests).
4. Credit pushes the user over their KYC cap: credited in full, spend-locked, and the drift check still matches (Task 3 `test_over_cap_credits_and_locks`).
5. A `paystack` wallet with Anchor money, and an `anchor` wallet with a Paystack card top-up: neither is silently "fixed"; the first is skipped by reconcile, the second becomes a drift row (Task 5 tests).

---

### Task 0: Sandbox probes (done 2026-12-03) and one dashboard simulation

**Files:** `timp/docs/research/anchor-sandbox-captures/2026-12-03-phase3/` (23 captures + `README.md`, written).

- [x] **Probe A to G (done):** findings in the README. Key facts: inbound simulation needs a dashboard login, API key gets 403 [p3 06]; inbound fetch of an unknown id is **412**, not 404 [p3 05]; `GET /inbound-transfers?accountId=` filters correctly [p3 21, 22]; book credits never appear in the inbound list [p3 13]; `/transactions` is stale for minutes [p3 12, 20]; balance has `availableBalance` (ledger minus hold) in kobo [p3 08]; webhooks/events cannot be listed with the key [p3 02, 03].
- [ ] **Step B (needs Adebayo, open question 2a):** after his dashboard simulation into account ending 9098 and one Resend, read the two stored rows on staging read-only (`SELECT event_type, provider_event_id, raw, created_at FROM webhook_events WHERE provider='anchor' ORDER BY created_at DESC LIMIT 5`, same access method phase 1 used, his approval once), and `GET /inbound-transfers?accountId=17961631162211-anc_acc`. Save as `24-*.json` onward (scrubbed). Record: event types delivered (`nip.inbound.received`? `.completed`?), envelope (bare or wrapped), where the transfer id sits, whether Resend reuses the event id, inbound `type`. Also ask Adebayo to confirm in the dashboard (Settings, Developers, Webhooks; the API key cannot list webhooks [p3 02]) that the sandbox subscription is `AtLeastOnce` and includes `nip.inbound.completed`; note the answer. If no event arrives within 10 minutes, record that and go on (L4 backstop covers it). Update the README and tell the lead before Task 3 starts.

### Task 1: Schema: wallet provider, drift table, replay bookkeeping

**Files:**
- Create: `app/db/models/anchor_balance_drift.py`; `alembic/versions/202612030001_anchor_money_in.py` (down_revision = current single head, `202612020001` unless develop moved)
- Modify: `app/db/models/wallet.py`, `app/db/models/webhook_event.py`, `app/db/models/anchor_account.py`, `app/db/models/_enums.py`, `app/db/models/__init__.py`
- Test: `tests/db/test_anchor_money_in_models.py`

**Interfaces (produces):**
- `WalletProvider(str, Enum)`: `paystack`, `anchor`. `Wallet.provider` enum `wallet_provider_enum`, not null, server default `paystack`.
- `WebhookEvent.attempts` int not null default 0; `WebhookEvent.last_error` string(120) nullable (an outcome code, never a body).
- `AnchorAccount.reconciled_at` tz datetime nullable, indexed.
- `DriftStatus(str, Enum)`: `suspect`, `open`, `acknowledged`, `cleared`. Table `anchor_balance_drifts`: `id` uuid pk; `user_id` FK users not null, indexed; `anchor_account_id` FK anchor_accounts not null; `status` enum not null; `anchor_available_kobo` bigint; `mirror_kobo` bigint; `diff_kobo` bigint (anchor minus mirror); `first_seen_at`, `last_seen_at` tz not null; `passes` int default 1; `acknowledged_by` uuid nullable; `acknowledged_at` tz nullable; `note` text nullable; timestamps. At most one row per user in `suspect|open`: partial unique index `uq_drift_live_per_user` on `user_id` where `status in ('suspect','open')` (`postgresql_where` + `sqlite_where`).
- If `notification_logs.event` is a Postgres enum, the migration adds `anchor_money_received` with `ALTER TYPE ... ADD VALUE IF NOT EXISTS` in an autocommit block (pattern `202604151100_add_email_verified_to_users.py:38`); downgrade leaves it (note it).

- [ ] **Step 1:** Failing tests: `test_wallet_provider_defaults_paystack`; `test_one_live_drift_per_user` (second `open` for the same user raises `IntegrityError`; an `open` plus a `cleared` is allowed); `test_webhook_event_attempts_default_zero`.
- [ ] **Step 2:** Run `.venv/bin/pytest tests/db/test_anchor_money_in_models.py --no-cov -q`. Expected: FAIL.
- [ ] **Step 3:** Implement models + migration. `poetry run alembic heads` shows one head; upgrade, downgrade, upgrade on a scratch Postgres.
- [ ] **Step 4:** Run tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): wallet provider, balance drift table and webhook replay bookkeeping`.

### Task 2: Anchor client: inbound transfers

**Files:**
- Modify: `app/integrations/anchor/client.py`, `fake.py`, `schemas.py`
- Test: `tests/integrations/test_anchor_client_inbound.py`, `tests/integrations/test_anchor_fake_inbound.py`

**Interfaces (produces):**
- `InboundTransfer(BaseModel)`: `id: str`, `type: str`, `status: str`, `amount_kobo: int`, `account_id: str`, `reference: str | None`, `session_id: str | None`, `source_account_name: str | None`, `source_account_number: str | None` (held in memory only; the service masks it), `source_bank_name: str | None`, `description: str | None`, `created_at: str | None`.
- `async get_inbound_transfer(inbound_id: str) -> InboundTransfer | None`: `GET /api/v1/inbound-transfers/{id}`; 412 or 404 whose detail contains "not found" -> `None`; other errors as today; GET so retried on 502/503 by `_request`.
- `async list_inbound_transfers(account_id: str, *, size: int = 20) -> list[InboundTransfer]`: `GET /api/v1/inbound-transfers?accountId={id}&size={size}` (page 0, newest first).
- Parsing reads `attributes.amount` (int kobo), `attributes.sourceAccountName`, `sourceAccountNumber`, `sourceBank.name`, `sessionId`, `reference`, `description`, `status`, `relationships.account.data.id`; a missing `amount`/`status`/account raises `AnchorUnavailable(200, "unreadable_response")`. Never logs a body.
- Fake: `add_inbound(account_id: str, amount_kobo: int, *, status="COMPLETED", type="InboundNIPTransfer", sender_name="James Doe Smith", sender_account="8166666666", bank="Paycom(opay)") -> str` (returns id and raises the fake balance of that account when COMPLETED); `get_inbound_transfer`, `list_inbound_transfers`; `fail_next` reused.

- [ ] **Step 1:** Failing tests with `httpx.MockTransport` bodies from [p3 18] and the docs sample (api notes §4, `InboundNIPTransfer` with `sourceAccountName` and `sourceBank`): `test_get_inbound_parses_docs_sample` (amount 100000, sender "James Doe Smith", bank "Paycom(opay)", session id, account id); `test_get_inbound_sandbox_funding_shape` [p3 18]; `test_get_inbound_412_not_found_returns_none` [p3 05]; `test_get_inbound_missing_amount_raises_unavailable`; `test_list_inbound_filters_by_account_query` (asserts `accountId=` in the URL) [p3 21]; `test_list_inbound_empty` [p3 22]; `test_inbound_body_never_logged` (caplog has no sender account digits). Fake tests for `add_inbound`.
- [ ] **Step 2:** Run both files. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): inbound transfer fetch and list client calls`.

### Task 3: `AnchorInboundService`: confirm and credit once

**Files:**
- Create: `app/services/anchor_inbound_service.py`
- Modify: `app/services/transaction_service.py` (`create(..., commit: bool = True)`, `transition(..., commit: bool = True)`; defaults keep every caller unchanged), `app/services/notification_service.py` (+ `anchor_money_received` event, category, push copy, email subject, `build_money_received_context`), email templates `anchor_money_received.html/.txt` (new) and `anchor_account_opened.html/.txt` + its push copy (L10 copy)
- Test: `tests/services/test_anchor_inbound_service.py`, `tests/services/test_notification_money_received.py`

**Interfaces:**
- Consumes: Task 2 `get_inbound_transfer`, `InboundTransfer`; `WalletService.credit(..., over_cap=LOCK, idempotency_key=..., commit=False)`; `redact_digits`.
- Produces: `class InboundNotReady(Exception)` (raised by callers for `not_completed`/`not_found`, carries the outcome); `InboundOutcome(str, Enum)`: `credited`, `already_applied`, `unknown_account`, `not_completed`, `not_found`, `rejected_type`. `class AnchorInboundService(db: Session, client)` with `async def apply(self, inbound_id: str, *, source: Literal["webhook","replay","reconcile"]) -> InboundResult` where `InboundResult(outcome: InboundOutcome, tx_reference: str | None, user_id: UUID | None, amount: Decimal | None, new_balance: Decimal | None)`. It **stages but never commits** (the caller commits; Task 4/5).
- Algorithm (fixed by L1, L3, L11):
  1. `t = await client.get_inbound_transfer(inbound_id)` (no DB lock held). `None` -> `not_found`. Type not allowed (L3) -> `rejected_type`. `status != "COMPLETED"` -> `not_completed`.
  2. Account: `AnchorAccount` by `deposit_account_id == t.account_id`; none -> `unknown_account` (log ids only).
  3. Fast path: a `Payment` with `provider_reference == f"anchor:{t.id}"` exists -> `already_applied`.
  4. Inside a `begin_nested()` savepoint: build `Transaction` (`type=wallet_funding`, `amount = Decimal(t.amount_kobo) / 100`, meta per L11 plus `credit_source: source`) via `TransactionService.create(commit=False)`; add `Payment(provider="anchor", provider_reference=f"anchor:{t.id}", transaction_id=tx.id, status=success, method="bank_transfer", bank_name=t.source_bank_name)`; flush. `IntegrityError` -> roll back the savepoint only -> `already_applied`.
  5. `new_balance = WalletService.credit(user_id, amount, over_cap=LOCK, idempotency_key=f"anchor_in:{t.id}", commit=False)`; `transition(tx, success, reason=f"anchor.inbound.{source}", context={"anchor_inbound_id": t.id}, commit=False)`.
  6. Return `credited`. The caller, after its commit, calls `dispatch_money_received(result)` (module function: `dispatch_delay(event=anchor_money_received, context=build_money_received_context(amount, balance, reference, sender_name))`, best effort, logged on failure).
- `WalletService.credit`'s key-collision branch calls `self._db.rollback()` on the whole session; step 3 and the payment savepoint in step 4 make that branch unreachable here; a test proves the collision still cannot double credit.

- [ ] **Step 1:** Failing tests (FakeAnchorClient, SQLite): `test_completed_inbound_credits_once_with_meta` (amount 100000 kobo -> ₦1,000.00, tx `success`, meta keys per L11, `sender_account_masked == "****6666"`, no 10-digit run in meta); `test_second_apply_same_transfer_is_already_applied` (balance unchanged); `test_two_events_same_transfer_credit_once` (two `apply` calls, one tx, one payment); `test_pending_inbound_not_credited`; `test_unknown_account_not_credited`; `test_not_found_412_not_credited`; `test_sandbox_funding_type_only_on_sandbox_host` (rejected with a non-sandbox `ANCHOR_BASE_URL`); `test_payload_amount_is_ignored` (service only takes an id; fake transfer amount wins); `test_over_cap_credits_and_locks` (tier 1 near cap: credited in full, `spend_locked`); `test_apply_does_not_commit` (caller rollback leaves nothing); `test_credit_key_collision_cannot_double_credit` (pre-insert `wallet_credit_keys` row `anchor_in:<id>` with no payment row: balance unchanged). Notification tests: push copy exact for the L10 sample; no dashes in any new/changed copy (regex `[–—]`); account-opened copy contains "receive money".
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/services/test_wallet_service*.py` and `tests/services/test_transaction_service*.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): confirm-then-credit service for inbound transfers`.
- [ ] **Step 6:** Opus review of this task (money path). Fix findings before Task 4.

### Task 4: Webhook: IP allow-list, money handler, reprocess and replay

**Files:**
- Modify: `app/api/v1/endpoints/webhooks.py` (`anchor_webhook`, `_anchor_dispatch`, `ANCHOR_EVENT_HANDLERS` type), `app/core/config.py` (`ANCHOR_WEBHOOK_ALLOWED_IPS: str = "18.133.55.102"`, comma-separated; startup validator: production with an empty list refuses to start, as the phase 2 alias guard does), `app/services/anchor_events.py` (+ `handle_inbound_completed`), `app/workers/tasks/anchor_tasks.py` (+ `replay_anchor_events`), `app/workers/celery_app.py` (beat every 2 min)
- Test: `tests/api/test_webhooks_anchor_money_in.py`, `tests/workers/test_anchor_replay.py`, existing `tests/api/test_webhooks_anchor*.py` (update fixtures for the allow-list)

**Interfaces:**
- Handler registry becomes `dict[str, Callable[[Session, dict], None | Awaitable[InboundResult | None]]]`; `_anchor_dispatch` is `async` and awaits coroutine handlers. After the handler returns it sets `we.processed = True`, increments nothing, commits once (handler's staged rows + `processed` together), then calls `dispatch_money_received` when the result is `credited`. On exception: rollback, `we.attempts += 1`, `we.last_error = <outcome or exception class name>`, commit that bookkeeping, return 200.
- `handle_inbound_completed(db, payload)`: transfer id from `relationships.transfer.data.id` (bare or `{"data":...}`, reuse `_relationship_id`); missing id -> no-op processed. Calls `AnchorInboundService(db, select_anchor_client()).apply(id, source="webhook")`. Outcome `not_completed` or `not_found` raises `InboundNotReady` so the row stays `processed=false` for replay (a completed event whose fetch says pending means Anchor is behind). Outcomes `unknown_account`, `rejected_type`, `already_applied` -> processed.
- `ANCHOR_MONEY_EVENT_TYPES: frozenset[str]` in `app/services/anchor_events.py` lists the money types the replay sweep handles. Registered type: `nip.inbound.completed` only (plus any extra type Task 0 step B proves carries completed inbound money). `nip.inbound.received` stays unhandled (stored, no money).
- Receiver order: allow-list check on `request.client.host` (gunicorn's trusted-proxy resolution, `app/core/gunicorn_worker.py`) -> 403 `{"code":"FORBIDDEN_SOURCE"}` and a warning log with the IP only; then signature; then the existing insert. On `IntegrityError` for the event row: load it; `processed` -> `deduped`; not processed -> run `_anchor_dispatch` on it (reprocess), mirroring the Sogo route.
- `replay_anchor_events()`: rows `provider='anchor'`, `processed=false`, `event_type in ANCHOR_MONEY_EVENT_TYPES`, `created_at` older than 60 s, `attempts < 10`, oldest first, limit 50; each in its own session, replays from the stored scrubbed `raw` (the transfer id survives scrubbing; test it); the attempt that reaches 10 logs `anchor_event_replay_exhausted` at ERROR with the event id. Gated on `ANCHOR_ENABLED`. `await shutdown_http()` in `finally`.

- [ ] **Step 1:** Failing tests: `test_disallowed_ip_403_before_db_write` (no `webhook_events` row); `test_allowed_ip_credits_via_fetch` (signed bare docs payload -> wallet +₦1,000, row processed); `test_wrapped_envelope_credits` (phase 1 capture shape, `createdAt` as an array); `test_signature_alone_never_credits` (valid signature, fake has no such transfer -> 200, no credit, row unprocessed); `test_redelivery_of_unprocessed_row_reprocesses` (first delivery's fetch raises `AnchorUnavailable`, second delivery credits; never `deduped` before success); `test_duplicate_delivery_of_processed_row_deduped`; `test_completed_event_but_pending_transfer_stays_replayable`; `test_received_event_stored_no_credit`; `test_handler_failure_still_200_and_attempts_incremented`; `test_replay_sweep_credits_after_fetch_timeout`; `test_replay_skips_young_rows_and_exhausted_rows`; `test_replay_from_scrubbed_raw_keeps_transfer_id`; `test_prod_with_empty_allowlist_refuses_start`; `test_money_received_dispatched_once_after_commit`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/api/test_webhooks_anchor.py`, `tests/api/test_webhooks_anchor_kyc.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): credit inbound transfers from webhooks with IP allow-list and replay`.
- [ ] **Step 6:** Opus review of this task. Fix findings before Task 5.

### Task 5: Reconciliation pass, wallet provider flip, Master float alert

**Files:**
- Create: `app/services/anchor_reconcile_service.py`, `scripts/backfill_wallet_provider.py` (idempotent; dry run by default, `--apply` to write; prints counts only)
- Modify: `app/services/anchor_account_service.py` (on the transition to `active`: L6 flip, same commit), `app/workers/tasks/anchor_tasks.py` (+ `reconcile_anchor_balances`), `app/workers/celery_app.py` (beat `crontab(minute="*/5")`)
- Test: `tests/services/test_anchor_reconcile_service.py`, `tests/services/test_anchor_account_provider_flip.py`, `tests/workers/test_anchor_reconcile_task.py`

**Interfaces:**
- `class AnchorReconcileService(db: Session, client, *, now: Callable[[], datetime])` with `async def reconcile_account(self, anchor_account_id: UUID) -> ReconcileOutcome` (`matched`, `credited_then_matched`, `drift_suspect`, `drift_open`, `skipped`) and `async def check_master_float(self) -> None`.
- `reconcile_account` (fixed by L4, L5):
  1. Skip unless row `active`, `deposit_account_id` set, `wallets.provider == anchor`.
  2. `b = await client.get_balance(deposit_account_id)`; mirror = `int(wallet.balance * 100)`.
  3. If `b.available_kobo > mirror`: `list_inbound_transfers(account_id)`; for each `COMPLETED` item created more than 5 minutes ago with no `anchor:<id>` payment: `AnchorInboundService.apply(id, source="reconcile")`, commit, dispatch; then re-read balance and wallet.
  4. Equal -> any live drift row for the user becomes `cleared`; `reconciled_at = now`; `matched`/`credited_then_matched`.
  5. Not equal -> upsert the live drift row: none -> `suspect` (no alert); `suspect` -> `open`, `passes += 1`, log ERROR `anchor_drift_open user_id=<id> diff_kobo=<n>`; `open` -> update amounts, `passes += 1`, log ERROR again only if `diff_kobo` changed. Never writes `wallets.balance`, never calls a transfer.
- `check_master_float`: Master id via `list_org_accounts("MASTER")`; `available_kobo / 100 < AppSettingService.get_decimal("anchor_master_float_alert_naira", default=Decimal("50000"))` and `now().minute < 5` -> log ERROR `anchor_master_low available_naira=<n>`.
- `reconcile_anchor_balances()`: gated on `ANCHOR_ENABLED`; up to 100 accounts ordered `reconciled_at NULLS FIRST`; each in its own session; one `AnchorUnavailable` skips that account (logged), never the batch; then `check_master_float()`; `shutdown_http()` in `finally`; returns counts.
- Provider flip (L6) in `AnchorAccountService`: when status becomes `active`, set `wallet.provider = anchor` iff `wallet.balance == 0` and no `VirtualAccount` with status `active` for the user. `backfill_wallet_provider.py` applies the same rule to rows already `active` (staging only today).

- [ ] **Step 1:** Failing tests: `test_match_clears_live_drift`; `test_missed_webhook_credited_by_backstop_then_matched` (fake balance raised by `add_inbound`, no webhook: one tx with `credit_source=reconcile`); `test_backstop_skips_inbound_younger_than_5_min`; `test_reconcile_and_webhook_race_credits_once`; `test_first_mismatch_suspect_no_error_log`; `test_second_mismatch_open_logs_error_once`; `test_drift_never_changes_wallet_balance` (card top-up on an `anchor` wallet: mirror higher than Anchor -> drift, balance untouched); `test_paystack_wallet_skipped`; `test_anchor_unavailable_skips_account_not_batch`; `test_master_low_alert_only_in_first_5_minutes`; `test_flip_to_anchor_only_when_zero_balance_and_no_active_dva` (three cases); `test_backfill_dry_run_writes_nothing`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/services/test_anchor_account_service.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): balance reconciliation with drift list, inbound backstop and Master float alert`.
- [ ] **Step 6:** Opus review of this task.

### Task 6: Admin drift list and app-facing fields

**Files:**
- Modify: `app/api/v1/endpoints/admin.py`, `app/services/admin_service.py` (+ schema), `app/api/v1/endpoints/anchor_account.py` (`receiving_enabled`)
- Test: `tests/api/test_admin_anchor_drifts.py`, `tests/api/test_anchor_account_endpoints.py` (extend)

**Interfaces:**
- `GET /api/v1/admin/anchor/drifts?status=suspect|open|acknowledged|cleared` (default `open`; paged like `/admin/anchor/accounts`): items `{id, user_id, user_email, status, anchor_available, mirror, diff, first_seen_at, last_seen_at, passes, note}` with money in naira strings.
- `POST /api/v1/admin/anchor/drifts/{id}/acknowledge` body `{"note": str}` (3..500 chars): only from `open`; sets `acknowledged`, `acknowledged_by` (admin id), `acknowledged_at`; 409 `DRIFT_NOT_OPEN` otherwise. Acknowledging changes no money. A later pass that still mismatches opens a new `suspect` row (the partial index allows it).
- Admin user detail `anchor` block gains `wallet_provider` and `open_drift` (`diff` or null).
- `GET /account/bank` gains `receiving_enabled: bool` (L14).

- [ ] **Step 1:** Failing tests: list filters and defaults to open; acknowledge happy path records admin id; acknowledge non-open 409; non-admin 401/403; user detail block fields; `receiving_enabled` true only for `active`.
- [ ] **Step 2 to 4:** Run (FAIL), implement, run (PASS).
- [ ] **Step 5:** Commit `feat(admin): Anchor balance drift list and acknowledge`.

### Task 7: Backend PR, Opus whole-diff review, SOP and checklist

- [ ] **Step 1:** Local checks (Global Constraints). Push `feature/anchor-phase3-money-in`, open PR to `develop` (body: summary, L1 to L14, open questions, test list, "prod flag stays off"; no attribution). One Opus review of the whole diff. Fix findings. CI green. Report to the lead with the PR link; do not merge.
- [ ] **Step 2:** SOP `docs/sop/2026-12-0x-anchor-phase3-money-in.md` (what/why/how/files/verification/operate: `ANCHOR_WEBHOOK_ALLOWED_IPS`, the app setting, the backfill script, how to read the drift list, expected staging drift sources until phase 4; roll back: unregister handler type, beat off) and checklist ticks. Follow-ups: phase 7 mixed-wallet migration amount (L6), live ₦10,000 levy test (L8), admin console UI for the drift list (marketing repo), card/bill/refund paths in phase 4.

### Task 8 (mobile): data and refresh on money in

**Files (under `timpbills/`):**
- Modify: `lib/features/bank_account/data/dto/bank_account_status.dart` (`receivingEnabled`, default false), `lib/features/notifications/application/push_token_service.dart` (foreground listener in all builds), `lib/features/notifications/application/push_deep_link.dart` (`transactionEvents` gains `anchor_money_received`, `wallet_funded`), the app shell that observes lifecycle (resume refresh)
- Create: `lib/features/notifications/application/money_in_refresher.dart`
- Test: `test/features/bank_account/dto_test.dart` (extend), `test/features/notifications/money_in_refresher_test.dart`, `test/features/notifications/push_deep_link_test.dart` (extend)

**Interfaces:** `MoneyInRefresher(Ref ref, {Duration minGap = const Duration(seconds: 30), DateTime Function() now})` with `onPush(Map<String, dynamic> data)` (for `anchor_money_received` and `wallet_funded`: `ref.invalidate(walletControllerProvider)`, `ref.invalidate(transactionsControllerProvider)`) and `onResume()` (invalidates `walletControllerProvider` at most once per `minGap`). Not a money path (no change to `money_paths.dart`).

- [ ] Steps: failing tests (push of each event invalidates both providers; other events do nothing; resume throttled with a fake clock; deep link for `anchor_money_received` with a reference routes to the transaction detail; DTO default false) -> run FAIL -> implement -> PASS -> commit `feat(wallet): refresh balance and history when money arrives`.

### Task 9 (mobile): incoming transfer receipt, Home card and Fund page copy

**Files:** Modify `lib/features/transactions/presentation/widgets/shared/tx_detail_components.dart` (`_paymentMethod`: `funding_channel == "anchor_nip"` -> "Bank transfer", `dedicated_nuban` -> "Bank transfer", else "Paystack (Card)"; entries From, Bank, Account, Narration, Session ID copyable), `lib/features/transactions/presentation/widgets/shareable_receipt_card.dart` (wallet_funding credit rows: Sender, Bank, Account), `lib/features/transactions/domain/tx_display.dart` (title "Transfer from {sender_name}" when present, else "Money received"), `lib/features/bank_account/presentation/widgets/bank_account_card.dart` (active copy), `lib/features/wallet/presentation/pages/fund_wallet_page.dart` (L13); Test: `test/features/transactions/tx_detail_anchor_inbound_test.dart`, `test/features/transactions/shareable_receipt_card_test.dart` (extend), `test/features/bank_account/bank_account_card_test.dart` (extend), `test/features/wallet/fund_wallet_page_test.dart` (extend)

**Copy (exact, no dashes):** Home card when active, under the number: "Receive money from any bank into this account." Fund wallet bank-transfer section when active: title "Your Timpbills account", body "Transfer from any bank app to this account. Your balance updates as soon as it lands." Detail labels: "From", "Bank", "Account", "Narration", "Session ID".

- [ ] Steps: failing widget tests (meta fixture copied from the Task 3 tx meta: method "Bank transfer", sender, bank, `****6666`, session id copy; a card funding tx still shows "Paystack (Card)"; DVA shows "Bank transfer"; Home card copy only when `receivingEnabled`; Fund page shows Anchor details when active and Paystack DVA otherwise) -> run FAIL -> implement -> PASS -> `flutter analyze` clean -> headless PNG renders of the receipt and Home card checked by eye -> commit `feat(transactions): incoming bank transfer receipt and receive copy`.
- [ ] Final: push `main`; staging APK only if the lead asks; SOP `timpbills/docs/sop/2026-12-0x-anchor-money-in-app.md` and checklist ticks; report to the lead (about 15 lines + ledger path `timp/docs/ledgers/2026-12-03-anchor-phase3-money-in/`).

### Task 10: Staging live captures and FE guide (after the lead merges on Adebayo's word)

- [ ] **Step 1:** After deploy, run `scripts/backfill_wallet_provider.py` on staging (dry run, then `--apply` with the lead's go); confirm test user 1 is `anchor`.
- [ ] **Step 2 (needs Adebayo, open question 2b):** he simulates ₦500 into test user 1's account from the sandbox dashboard. Capture to `docs/fe-integration-captures/anchor-phase3-staging/`: `GET /wallet` before/after, the `webhook_events` row (scrubbed), `GET /transactions` list item and `GET /transactions/{reference}`, `GET /account/bank`, the push payload from `notification_logs`. Then he presses Resend on that event: capture that the second delivery returns `deduped` and the balance did not move. Then ₦15,000: capture whether any levy appears (sandbox: expected none). Wait one reconcile pass and capture `GET /admin/anchor/drifts` (expected empty for user 1). Placeholders for names, NUBANs, tokens.
- [ ] **Step 3:** Write `docs/fe-integration-guide-anchor-money-in.md` from those captures only: what triggers it, the push event and data, the tx `meta` keys (and that `sender_account_masked` is last 4 only; DVA credits use `dedicated_nuban` with different keys), `receiving_enabled`, refresh guidance (push + resume, no polling loop), UX rules (over-cap lock message, "Bank transfer" method label), and a verification table. Mark **not verified live**: inbound levy (L8), reconciler backstop crediting on staging (unit-tested; only provable by dropping a delivery), replay sweep. Commit on a `docs/anchor-phase3-fe-guide` branch, PR to `develop`.

### Task 11: Device smoke (Adebayo, on the staging APK, Android device)

1. Sign in as test user 1. Home card shows the account number and "Receive money from any bank into this account."
2. Fund wallet: "Bank transfer" shows the Timpbills (Providus) account, not the Paystack one.
3. Keep the app open on Home. In the Anchor sandbox dashboard, Simulate Transfer ₦500 to that account. Within about 10 seconds: push "Money received", balance on Home goes up by ₦500 without pulling down, the history row reads "Transfer from ...".
4. Tap the push: the receipt opens with method "Bank transfer", From, Bank, Account (last 4), Session ID; share the receipt.
5. Put the app in the background, simulate ₦200, reopen: balance already updated.
6. In the dashboard press Resend on the ₦500 event: no second push, balance unchanged.
7. Lead checks after 10 minutes: no `open` drift for user 1; admin drift list loads.
Pass = all seven. Production stays off (L7, open question 1).

---

## Addendum (2026-12-03, after merge): inbound arrives as a Payment, not a NIP inbound transfer

Live on staging, a bank transfer into a customer's account number (an Anchor VirtualNuban) became a **Payment**, settled as an `NIPTransaction` (`transactionType: "Settlement"`) and announced only by `transaction.created`. No `nip.inbound.*` event fired and nothing appeared in `/inbound-transfers`, so Tasks 3 to 5 as written never credited it. The drift reconciler flagged it, as designed.

Why the plan assumed `nip.inbound.*`: the documented inbound path, plus a sandbox whose "Simulate Transfer" makes book transfers. An inbound simulation from code (`POST /transaction-notification`, which our API key can call) only turned up after the merge.

Fix: branch `fix/anchor-inbound-payments` (SOP `docs/sop/2026-12-03-anchor-inbound-payments.md`). It handles `transaction.created` by fetching the transaction and then the Payment, credits `sum(settledAmount)` keyed on the Payment id, and adds a `GET /payments?accountId=` backstop. The `nip.inbound` handler and the `/inbound-transfers` backstop stay, in case production uses them.
