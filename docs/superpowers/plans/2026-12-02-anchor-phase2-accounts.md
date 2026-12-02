# Anchor BaaS Phase 2: Accounts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A user who passes BVN (Dojah selfie, as today) gets an Anchor customer, `TIER_2` verification, a SAVINGS deposit account and a Providus NUBAN, shown in the app; BVN/NIN are kept encrypted; a BVN phone mismatch is fixed by an OTP to the BVN phone. Everything sits behind `ANCHOR_ENABLED`.

**Architecture:** BVN pass in `KycService` stores the BVN encrypted (phase 1 `pii_crypto`) and enqueues a Celery task. A new `AnchorAccountService` drives one `anchor_accounts` row per user through a small state machine (customer, verification, account, number). Webhooks and a 2-minute beat sweep only *nudge* that machine; every step re-reads Anchor's state with our key, so a forged or missed webhook cannot move a user. The app gets one status endpoint, a phone re-verify pair, and new screens for the BVN step, "Opening your account" and the account card.

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Celery (`asyncio.run` inside tasks, like `gift_card_tasks.py`), httpx via `app/integrations/anchor/`, pytest. Flutter: GoRouter, Riverpod, freezed, Dio.

**Spec:** `/Users/adebayovictor/Documents/mobile/timp/docs/specs/2026-12-01-anchor-baas-design.md` (sections 3 D4 to D7, 5.2, 6, 7, 9, 10 phase 2, 14). Evidence: `timp/docs/research/2026-12-01-anchor-api-notes.md` §2, §3 and captures `timp/docs/research/anchor-sandbox-captures/2026-12-01/` (cite numbers in tests). Phase 1 plan (same folder) shows the client patterns.

## Lead's calls in this plan (Adebayo to confirm with the plan)

| # | Call | Why |
|---|---|---|
| L1 | BVN source of truth is Dojah's server-side result (`government_data...entity.bvn`, already parsed in `app/integrations/dojah/client.py:147`). The app also sends the BVN it typed (spec 5.2 step 2) and the backend requires the two to match; if Dojah's record lacks the full number, the last 2 digits must match `masked_id`. | The app value alone is unverified input; Dojah's is the one the selfie was matched against. |
| L2 | Names and gender sent to Anchor come from the BVN record (Dojah) when present, else the user's profile; gender asked in the BVN step as Male/Female only when neither has it. | Anchor tier validation matches the BVN record; our free-text `full_name` and 4-value gender would cause needless rejections. |
| L3 | Phone mismatch is detected two ways: (a) before calling Anchor, if Dojah's BVN record carries a phone that differs from the login phone; (b) an Anchor rejection whose detail mentions phone. The OTP goes to the BVN phone from Dojah when we have it (user sees it masked, cannot type another); otherwise the user types it. | The sandbox approved mismatched phone and name [caps 51 to 58], so Anchor's rejection shape is unknown; (a) does not depend on it. |
| L4 | A second Timpbills user presenting a BVN already held by another user fails KYC with `bvn_in_use` (blind index check), no tier bump. | Anchor rejects it anyway ("Customer with BVN already exist" [cap 04, 05]); we fail fast with a clear message. |
| L5 | The Anchor customer is created **without** BVN; BVN goes only in the verification call. | Docs allow it [cap 06]; a create retried after a timeout then cannot be blocked by "BVN already exists" on an orphan we never saw. Probed in Task 0. |
| L6 | `ANCHOR_ENABLED` stays off in production until phase 3 (money in) ships: a number that does not credit the wallet is a trap. Staging gets it on after this phase merges. | Spec D3/5.3. |
| L7 | The BVN step in signup is skippable ("Later"); a user without BVN lands on Home as today (D4: bills by card only). Enforcing "no wallet without BVN" moves to phase 3/7 when Anchor is the wallet. | Avoids blocking signup on a third-party outage. |

## Global Constraints

- Backend branch `feature/anchor-phase2-accounts` off `origin/develop` (`7152d30` or newer); one PR to `develop`; never merge (the lead merges on Adebayo's own "merge #N"). Commit the untracked phase 1 plan and this plan on that branch. No `claude/` branch names.
- Mobile: commits to `main` in `/Users/adebayovictor/Documents/mobile/timp/timpbills`, after the backend PR is open (all new UI is gated on `anchor_enabled` from `/kyc/config`, so it is inert until the backend ships).
- No AI attribution in commits or PR bodies (no Co-Authored-By, no "Generated with", no session links).
- Local checks only: backend `poetry run ruff check app tests`, `poetry run ruff format --check app tests`, `poetry run mypy app`, plus the touched test files; migration upgrade/downgrade round trip on a scratch DB. Mobile `flutter analyze`, `dart format --set-exit-if-changed` on touched files, and touched test files. Never the full suite, a shard, e2e or coverage on this Mac. CI runs the rest.
- Never log, print, return, or store unencrypted: BVN, NIN, OTP codes, `ANCHOR_API_KEY`, `PII_*` keys. Never paste secrets or the staging password/PIN into files or reports. Adebayo edits env secrets himself.
- Anchor: phone sent as local `0XXXXXXXXXX` (cap 03), country `"NG"`, gender `"Male"|"Female"`, dateOfBirth `YYYY-MM-DD`, verification `level: "TIER_2"` with `level2{bvn,dateOfBirth,gender}` (cap 47), account `productName: "SAVINGS"` (cap 60).
- Copy: no em or en dashes anywhere user-facing; design-system components only (`AppText`, `AppButton`, `BrandTextField`, `context.semantic`); bottom sheets full width.
- Each decrypt of BVN/NIN writes one audit log line `pii_access field=bvn user_id=<id> purpose=<anchor_verify|...>` (no value).

## Review Focus

1. Anchor times out on `POST /customers` and the task retries: no second verified customer, and the user is not stuck (Task 0 probes what a retry gets; Task 4 test `test_create_customer_timeout_then_retry_reuses_or_recreates`).
2. Webhook `customer.identification.approved` arrives twice, or before our verify call returned, or for a customer id we do not know: the machine advances once, unknown ids are ignored, and nothing trusts the webhook body (Task 5 tests).
3. User taps "Verify" twice / app killed mid-Dojah: one KYC record resolves, one `anchor_accounts` row, one Anchor customer (unique `user_id`, row lock in `advance`).
4. OTP to the BVN phone: 3 wrong codes, cooldown and daily cap reuse today's rules; a code issued for another purpose or user is rejected (Task 6 tests).
5. Account deletion of a user with an Anchor account: BVN/NIN ciphertext survives anonymisation, the Anchor account is frozen, and nothing is purged before 5 years (Task 8 tests).

---

### Task 0: Sandbox probes (no app code)

**Files:** Create `timp/docs/research/anchor-sandbox-captures/2026-12-02-phase2/` captures + `README.md` with findings. Script lives in the scratchpad, not the repo.

Use `ANCHOR_API_KEY` from the decrypted staging env in memory only (never print it). Capture request/response bodies, redact keys.
- [ ] **Probe A:** create customer without `identificationLevel2`, then verify `TIER_2` with BVN `22222222200`-style test value; poll `GET /customers/{id}` until `verification.status` is `approved` (expect like cap 58).
- [ ] **Probe B:** repeat the same create body (same email/phone) to see whether Anchor rejects a duplicate email/phone or makes a second customer (decides Review Focus 1 handling).
- [ ] **Probe C:** `PUT /api/v1/customers/update/{id}` changing `phoneNumber` on an unverified customer; and on a verified one (expect refusal per docs). Record the accepted body shape.
- [ ] **Probe D:** create account (202, cap 60) then `GET /account-numbers?AccountId=` at 0 s, 1 s, 3 s; record when the NUBAN appears.
- [ ] **Probe E:** `POST /accounts/{id}/freeze` body/response for Task 8 (cap 126 shape).
- [ ] **Step F:** Write `README.md` (one line per probe: what was sent, what came back, decision). If Probe B shows duplicates are rejected, Task 3 must look up the customer before re-creating (store the id the moment create returns). Report findings to the lead before Task 3.

### Task 1: Schema: `anchor_accounts`, encrypted identity columns, OTP purpose

**Files:**
- Create: `app/db/models/anchor_account.py`; Alembic `alembic/versions/202612020001_anchor_accounts.py` (down_revision = current single head, `202611270001` unless develop moved)
- Modify: `app/db/models/user.py`, `app/db/models/kyc_record.py`, `app/db/models/otp.py`, `app/db/models/__init__.py`
- Test: `tests/db/test_anchor_account_model.py`

**Interfaces (produces):**
- `AnchorAccountStatus(str, Enum)`: `awaiting_bvn`, `customer_pending`, `kyc_pending`, `phone_reverify`, `kyc_rejected`, `kyc_error`, `account_pending`, `number_pending`, `active`, `frozen`.
- `AnchorAccount` table `anchor_accounts`: `id` uuid pk; `user_id` FK users unique not null; `status` enum not null default `awaiting_bvn`; `customer_id`, `deposit_account_id`, `account_number`, `account_name`, `bank_name`, `bank_code` (nullable strings; `customer_id` and `deposit_account_id` unique); `address_line1`, `city`, `state`, `postal_code` (nullable); `kyc_phone` (phone sent to Anchor, local format); `bvn_phone_ciphertext` (BVN record phone from Dojah, `encrypt_pii`, nullable); `bvn_phone_masked` (e.g. `0803****21`, nullable); `rejection_reason` text; `attempts` int default 0; `last_error` text; `next_attempt_at` tz datetime; timestamps.
- `User`: `bvn_ciphertext` text, `bvn_bidx` string(64) unique-nullable index, `nin_ciphertext` text, `nin_bidx` string(64) unique-nullable index, `pii_purge_after` tz datetime nullable; relationship `anchor_account` (uselist False).
- `KycRecord`: `id_ciphertext` text nullable (app-sent ID held encrypted until confirm, then cleared).
- `OtpPurpose.bvn_phone = "bvn_phone"`; migration runs `ALTER TYPE otp_purpose_enum ADD VALUE IF NOT EXISTS 'bvn_phone'` in `op.get_context().autocommit_block()` (pattern: `202604151100_add_email_verified_to_users.py:38`). Downgrade drops table/columns and leaves the enum value (note it).

- [ ] **Step 1:** Failing tests: `test_one_anchor_account_per_user` (second insert same user raises `IntegrityError`); `test_bvn_bidx_unique` (two users same bidx raises); `test_default_status_awaiting_bvn`.
- [ ] **Step 2:** Run `poetry run pytest tests/db/test_anchor_account_model.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement models + migration. Check `poetry run alembic heads` shows one head; upgrade, downgrade, upgrade on a scratch DB.
- [ ] **Step 4:** Run tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): anchor_accounts table, encrypted BVN/NIN columns, bvn_phone OTP purpose`.

### Task 2: Anchor client: customers, verification, accounts, numbers, freeze

**Files:**
- Modify: `app/integrations/anchor/client.py`, `fake.py`, `schemas.py`, `errors.py`
- Test: `tests/integrations/test_anchor_client_accounts.py`, `tests/integrations/test_anchor_fake_accounts.py`

**Interfaces (produces):**
- Schemas: `CustomerInput(first_name: str, last_name: str, middle_name: str | None, email: str, phone_local: str, address_line1: str, city: str, state: str, postal_code: str | None, user_ref: str)` (`user_ref` goes to `metadata.timpbills_user_id`); `Customer(id: str, verification_status: Literal["unverified","pending","approved","rejected","error","manualReview","reenter_information","awaitingDocument"] | str, verification_level: str | None, detail: str | None)`; `DepositAccount(id: str, account_name: str, status: str)`; `AccountNumber(account_number: str, account_name: str, bank_name: str, bank_code: str, status: str)`.
- Errors: `AnchorBvnInUse(AnchorError)` for 400 detail containing "BVN already exist" [cap 04]; `AnchorKycRequired(AnchorError)` for 400 "does not meet the KYC requirements" [cap 14] and 412 "has not completed the required kyc level"; `AnchorMasterUnfunded(AnchorError)` for 400 "Insufficient balance" on the verify call [cap 07].
- Client methods (async): `create_customer(c: CustomerInput) -> Customer`; `get_customer(customer_id: str) -> Customer` (reads `attributes.verification`, cap 58); `update_customer_phone(customer_id: str, phone_local: str) -> Customer` (body per Task 0 Probe C); `verify_customer_tier2(customer_id: str, *, bvn: str, date_of_birth: date, gender: Literal["Male","Female"]) -> None`; `create_deposit_account(customer_id: str) -> DepositAccount` (accepts 202); `get_account_numbers(deposit_account_id: str) -> list[AccountNumber]` (cap 64; bank from `attributes.bank.name/code`); `freeze_account(deposit_account_id: str, reason: str) -> None`. POSTs never retried in `_request` (unchanged).
- Fake: same methods; hooks `set_kyc_outcome(outcome: Literal["approved","rejected_phone","rejected_other","error","pending"])`, `number_after_polls(n: int)`, `bvn_registry` (second customer verifying a used BVN raises `AnchorBvnInUse`); `fail_next` reused.

- [ ] **Step 1:** Failing tests with `httpx.MockTransport` bodies copied from captures: `test_create_customer_parses_id` (cap 06), `test_verify_tier2_body_shape` (assert exact JSON of cap 47 request), `test_verify_unfunded_master_raises` (cap 07), `test_get_customer_approved` (cap 58), `test_create_account_202` (cap 60), `test_account_numbers_parse` (cap 64: `2614785318`, `PROVIDUS BANK`, `000023`), `test_account_numbers_empty_list`, `test_bvn_in_use_raises` (cap 04), `test_kyc_required_raises` (cap 14), `test_bvn_never_in_logs` (`caplog` has no BVN after verify, success and error paths). Fake tests for each hook.
- [ ] **Step 2:** Run both files. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): customer, KYC, deposit account and account-number client calls`.

### Task 3: `AnchorAccountService` state machine

**Files:**
- Create: `app/services/anchor_account_service.py`, `app/core/pii_access.py`
- Test: `tests/services/test_anchor_account_service.py`

**Interfaces:**
- Consumes: Task 1 models, Task 2 client, `decrypt_pii`.
- Produces: `read_bvn(user: User, *, purpose: str) -> str` in `pii_access.py` (decrypt + audit log line; raises `PiiMissing` if no ciphertext). `class AnchorAccountService(db: Session, client)` with `async def advance(self, user_id: UUID) -> AnchorAccount`: locks the row (`with_for_update`, lock released before each HTTP call and re-checked after, as `KycService.confirm_verification` does), then one step per call until it must wait:
  - `awaiting_bvn` and user has `bvn_ciphertext` + address + gender + DOB -> `customer_pending`.
  - `customer_pending` -> `create_customer` (names/gender per L2), store `customer_id` and commit immediately -> `kyc_pending` after `verify_customer_tier2`. Pre-check L3(a): if `bvn_phone` known and differs from login phone -> `phone_reverify` instead of verifying.
  - `kyc_pending` -> `get_customer`: `approved` -> `account_pending`; `rejected` with "phone" in detail -> `phone_reverify`; other `rejected`/`manualReview`/`reenter_information` -> `kyc_rejected` (+ `rejection_reason`, admin-visible); `error` or `AnchorMasterUnfunded`/`AnchorUnavailable` -> `kyc_error` with `next_attempt_at` backoff 2, 5, 15, 60 min, then stays `kyc_error` and logs `anchor_account_stuck` at ERROR after 4 attempts; `pending`/`unverified` -> unchanged.
  - `account_pending` -> `create_deposit_account`, store id -> `number_pending`.
  - `number_pending` -> `get_account_numbers`; first ACTIVE number -> store fields, `active`, dispatch `NotificationEvent.anchor_account_opened` once.
  - `active`/`frozen`/`kyc_rejected`/`phone_reverify` -> no-op.
  - `def ensure_row(self, user: User, *, address: AddressIn | None, gender: str | None) -> AnchorAccount` (create-or-update, sync).
- Notification: add `anchor_account_opened` to `NotificationEvent`, category `transaction_alerts`, push + email "Your Timpbills account is ready. Account number <n>, Providus Bank." (no dashes).

- [ ] **Step 1:** Failing tests (FakeAnchorClient): `test_happy_path_reaches_active` (call `advance` until `active`; number `2614785318`-shaped from fake; exactly one notification); `test_phone_mismatch_precheck_goes_to_reverify_without_verify_call`; `test_anchor_reject_phone_goes_to_reverify`; `test_anchor_reject_other_goes_to_kyc_rejected`; `test_kyc_error_backs_off_and_retries`; `test_master_unfunded_is_kyc_error_not_rejected`; `test_create_customer_timeout_then_retry_reuses_or_recreates` (behaviour per Task 0 Probe B); `test_advance_is_idempotent_when_active`; `test_number_not_ready_stays_number_pending`; `test_bvn_decrypt_writes_audit_line_without_value`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): account opening state machine`.

### Task 4: BVN at KYC: capture, encrypt, cross-check, kick off

**Files:**
- Modify: `app/integrations/dojah/schemas.py` (add `id_number: SecretStr | None`, `identity_phone: str | None`, `identity_gender: str | None`, `identity_first_name`, `identity_last_name`, `identity_middle_name`), `app/integrations/dojah/client.py` (`_parse_result` fills them from the gov record: `phone_number1`/`phone_number`, `gender`, names; Dojah DOB stays unused), `app/integrations/dojah/fake.py`
- Modify: `app/services/kyc_service.py`, `app/schemas/kyc.py` (or wherever `KycStartRequest` lives), `app/api/v1/endpoints/kyc.py`
- Create: `app/workers/tasks/anchor_tasks.py` (`open_anchor_account(user_id: str)` -> `asyncio.run(AnchorAccountService(...).advance(...))`, looping `advance` up to 6 times while the status changes)
- Test: `tests/services/test_kyc_service_bvn_capture.py`, `tests/api/test_kyc_start_anchor_fields.py`, `tests/integrations/dojah/test_client_parse.py` (extend)

**Interfaces:**
- `KycStartRequest` gains `id_number: str | None` (11 digits, regex `^\d{11}$`, required when `verification_type == "bvn"` and `settings.ANCHOR_ENABLED`), `gender: Literal["male","female"] | None`, `address: AddressIn | None` (`line1` 3..120, `city` 2..60, `state` one of 36 states + FCT, `postal_code` optional `^\d{6}$`). Required only when ANCHOR_ENABLED and the user lacks them; missing -> 422 `code="profile_incomplete"` with `fields: [...]`.
- `start_verification` stores `encrypt_pii(id_number)` in `KycRecord.id_ciphertext`, calls `AnchorAccountService.ensure_row`.
- On BVN pass in `confirm_verification` (inside the existing success branch, same commit): L1 match check (mismatch -> record `failed`, reason `id_mismatch`); L4 `blind_index` check (taken by another user -> `failed`, `bvn_in_use`); else write `user.bvn_ciphertext/bvn_bidx`, clear `id_ciphertext`, store the Dojah BVN phone as `anchor_accounts.bvn_phone_ciphertext` + `bvn_phone_masked` (when present), names and gender for L2 on the row or user. After commit, if `ANCHOR_ENABLED`: `open_anchor_account.delay(str(user.id))`.
- On NIN pass: write `nin_ciphertext/nin_bidx` (D6), no Anchor call.
- `GET /kyc/config` gains `anchor_enabled: bool`.

- [ ] **Step 1:** Failing tests: `test_bvn_pass_stores_ciphertext_and_bidx_never_plain` (column value starts `k1:`; no 11-digit run in any column of user/kyc_record/anchor_accounts); `test_app_bvn_mismatch_fails_id_mismatch`; `test_bvn_in_use_fails`; `test_bvn_pass_enqueues_open_task_only_when_flag_on`; `test_nin_pass_stores_nin_ciphertext`; `test_start_requires_profile_fields_when_flag_on` (422 `profile_incomplete`, `fields == ["gender","address"]`); `test_start_ignores_profile_fields_when_flag_off`; `test_config_exposes_anchor_enabled`; parse test with a Dojah fixture carrying `phone_number1` and `gender`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus existing `tests/services/test_kyc_service*.py` and `tests/integrations/dojah/`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(kyc): keep BVN/NIN encrypted and open the Anchor account on BVN pass`.

### Task 5: Webhook handlers + sweep

**Files:**
- Create: `app/services/anchor_events.py` (handlers), register in `ANCHOR_EVENT_HANDLERS` (`app/api/v1/endpoints/webhooks.py:822`)
- Modify: `app/workers/tasks/anchor_tasks.py` (`sweep_anchor_accounts()`), `app/workers/celery_app.py` (beat every 2 min)
- Test: `tests/api/test_webhooks_anchor_kyc.py`, `tests/workers/test_anchor_sweep.py`

**Interfaces:**
- Handlers for `customer.identification.approved|rejected|error|manualReview|reenter_information` (customer id at `relationships.customer.data.id`, bare or `{"data":...}`) and `accountNumber.created` (deposit account id from relationships; payload not in docs, so match either `settlementAccount` or `account`, log the keys seen on first event). Each looks up the `anchor_accounts` row by `customer_id`/`deposit_account_id` and calls `open_anchor_account.delay(user_id)`; unknown id -> no-op. Handlers never set status from the payload (the task re-reads Anchor).
- `sweep_anchor_accounts()`: rows in `customer_pending|kyc_pending|kyc_error|account_pending|number_pending` with `updated_at` older than 60 s and `next_attempt_at` null or past, oldest first, limit 50, each `advance` in its own session.

- [ ] **Step 1:** Failing tests: `test_approved_event_enqueues_advance_for_known_customer`; `test_event_for_unknown_customer_is_noop_and_processed`; `test_duplicate_delivery_enqueues_at_most_twice_and_state_advances_once` (advance idempotent); `test_wrapped_and_bare_payloads`; `test_sweep_picks_stale_rows_only`; `test_sweep_respects_next_attempt_at`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/api/test_webhooks_anchor.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): KYC and account-number webhook handlers with polling sweep`.

### Task 6: App endpoints: account status and phone re-verify

**Files:**
- Create: `app/api/v1/endpoints/anchor_account.py` (router prefix `/account/bank`), `app/schemas/anchor_account.py`
- Modify: `app/api/v1/api.py` (include router), `app/services/anchor_account_service.py`
- Test: `tests/api/test_anchor_account_endpoints.py`

**Interfaces:**
- `GET /api/v1/account/bank` (auth): flag off -> 200 `{"enabled": false}`; else `{"enabled": true, "status": <AnchorAccountStatus>, "account_number": str|null, "account_name": str|null, "bank_name": str|null, "bvn_phone_masked": str|null, "needs_phone_input": bool, "message": str|null}`. `message` is user copy for `kyc_rejected` ("We could not confirm your BVN details. Our team will review and contact you.") and `kyc_error` ("Still working on it. We will notify you when your account is ready.").
- `POST /api/v1/account/bank/phone/start` body `{"phone": str|null}`: only in `phone_reverify`; uses the encrypted BVN phone if present (body ignored), else requires `phone` (Nigerian, normalised); sends a 6-digit OTP with `OtpPurpose.bvn_phone` via Termii, reusing `_check_otp_cooldown` and hashing (`hash_pin_async`); 409 `not_in_phone_reverify`, 429 `otp_cooldown`/`otp_daily_cap` as today.
- `POST /api/v1/account/bank/phone/confirm` body `{"code": "123456"}`: 3 attempts, expiry as phone OTPs today; on success `update_customer_phone` + `verify_customer_tier2`, status `kyc_pending`, `kyc_phone` set, enqueue advance; the login phone (`users.phone`) never changes. 400 `otp_invalid`, 410 `otp_expired`.
- Rate limit both POSTs `5/minute` per user with the existing limiter.

- [ ] **Step 1:** Failing tests: status shape for flag off, `active`, `phone_reverify` (masked phone, `needs_phone_input` false when BVN phone known); start uses BVN phone and ignores body phone; start requires phone when unknown; confirm happy path calls update + verify and never changes `users.phone`; wrong code 3 times then locked; OTP of another purpose rejected; 409 outside `phone_reverify`; no BVN/phone/OTP in response bodies or logs.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): account status and BVN phone re-verify endpoints`.

### Task 7: Admin visibility

**Files:**
- Modify: admin user detail in `app/services/admin_service.py` + its schema; Test: `tests/api/test_admin_user_anchor_block.py`

**Interfaces:** admin user detail gains `anchor: {status, customer_id, deposit_account_id, account_number, bank_name, rejection_reason, attempts, bvn_masked}` where `bvn_masked` is `"*********" + last 2` derived from the ciphertext through `read_bvn(purpose="admin_view")`. `GET /admin/anchor/accounts?status=kyc_rejected|kyc_error|phone_reverify` lists rows for review (paged, admin auth as existing admin routes).

- [ ] **Step 1:** Failing tests: block present and masked; list filters by status; non-admin 401/403.
- [ ] **Step 2 to 4:** Run (FAIL), implement, run (PASS).
- [ ] **Step 5:** Commit `feat(admin): Anchor account status and KYC review list`.

### Task 8: Account deletion: freeze and 5-year retention

**Files:**
- Modify: `app/services/account_deletion_service.py`, `app/workers/tasks/account_tasks.py`, `app/workers/celery_app.py`
- Test: `tests/services/test_account_deletion_anchor.py`

**Interfaces:** at anonymisation: if `anchor_account.deposit_account_id`, `freeze_account(reason="account_closed")` (failure logged + retried by the next sweep, never blocks anonymisation), status `frozen`; keep `bvn_ciphertext`/`nin_ciphertext` and their blind indexes (AML lookups), set `pii_purge_after = anonymized_at + 5 years`. New daily beat `purge_expired_pii` nulls `bvn_*`, `nin_*`, `anchor_accounts.bvn_phone_ciphertext` where `pii_purge_after < now()`.

- [ ] **Step 1:** Failing tests: anonymise keeps ciphertext and sets purge date; freeze called once; freeze failure does not raise; purge clears only expired rows.
- [ ] **Step 2 to 4:** Run (FAIL), implement, run (PASS).
- [ ] **Step 5:** Commit `feat(anchor): freeze account and retain encrypted IDs 5 years on deletion`.

### Task 9: Backend PR, Opus review, staging live captures, docs

- [ ] **Step 1:** Local checks (Global Constraints). Push `feature/anchor-phase2-accounts`, open PR to `develop` (body: summary, lead's calls L1 to L7, test list; no attribution). One Opus review of the whole diff (PII + OTP + auth are security-critical; per-task Opus review for Tasks 4 and 6 too). Fix findings. CI green. Report to the lead with PR link; do not merge.
- [ ] **Step 2 (after the lead merges on Adebayo's word):** Adebayo sets `ANCHOR_ENABLED=true` in `.env.staging` himself (lead gives him the line). After deploy, run the journey on staging with a test user: KYC config, start with profile fields, Dojah (sandbox) confirm, status polling to `active`, `GET /account/bank`. Capture every request/response to `timp/docs/fe-integration-captures/anchor-phase2/` (BVN, phone, tokens replaced with labelled placeholders).
- [ ] **Step 3:** Write `timpbills-backend/docs/fe-integration-guide-anchor-accounts.md` from those captures: endpoints, error codes, status machine with app action per state, polling (every 3 s for 60 s, then rely on push), field traps (`enabled:false` vs 404; `account_number` null until `active`), UX rules (login phone never changes; masked BVN phone). Mark `phone_reverify` and `kyc_rejected` as **not verified live** (sandbox approves mismatches [caps 51 to 58]; shapes from the fake), with a verification table.
- [ ] **Step 4:** SOP `docs/sop/2026-12-xx-anchor-phase2-accounts.md` + checklist ticks in `docs/checklist/master-build-checklist.md` (and the timp-level checklist if it tracks Anchor).

### Task 10 (mobile): data layer

**Files (under `timpbills/`):**
- Create: `lib/features/bank_account/data/dto/bank_account_status.dart` (freezed, snake_case JSON per Task 6), `lib/features/bank_account/data/http_bank_account_repository.dart`, `lib/features/bank_account/domain/bank_account_repository.dart`, `fake_bank_account_repository.dart`, `bank_account_providers.dart`
- Modify: `lib/features/kyc/data/dto/kyc_config.dart` (`anchorEnabled` default false), `lib/features/kyc/data/http_kyc_repository.dart` (`startVerification` sends `id_number`, `gender`, `address` when given), `lib/features/kyc/domain/kyc_repository.dart`
- Test: `test/features/bank_account/dto_test.dart`, `http_bank_account_repository_request_shape_test.dart`, extend `test/features/kyc/http_kyc_repository_request_shape_test.dart`

**Interfaces:** `BankAccountRepository.status() -> Future<BankAccountStatus>`, `startPhoneReverify({String? phone}) -> Future<void>`, `confirmPhoneReverify(String code) -> Future<void>`; `bankAccountStatusProvider` (autoDispose FutureProvider). Errors map `profile_incomplete`, `otp_invalid`, `otp_expired`, `otp_cooldown`, `not_in_phone_reverify` to typed failures as other repos do. Not money paths (no change to `money_paths.dart`).

- [ ] Steps: failing tests (DTO round trip incl. `enabled:false`; request shapes; error mapping) -> `flutter test test/features/bank_account test/features/kyc/http_kyc_repository_request_shape_test.dart` FAIL -> implement + build_runner for freezed -> PASS -> commit `feat(bank-account): status and phone re-verify data layer`.

### Task 11 (mobile): BVN step collects gender + address, sends BVN

**Files:** Modify `lib/features/kyc/presentation/pages/kyc_bvn_page.dart`, `lib/features/kyc/presentation/controllers/kyc_controller.dart`; Create `lib/features/kyc/presentation/widgets/kyc_address_fields.dart`; Test `test/features/kyc/kyc_bvn_page_test.dart` (extend), `kyc_controller_test.dart` (extend)

**Interfaces:** when `config.anchorEnabled`: show gender (Male/Female choice sheet, full width) if `me.gender` not male/female, and address fields (line 1, city, state picker of 36 states + FCT, postal code optional) if `me.address` empty; pass them and the typed BVN to `startVerification`. On BVN success with `anchorEnabled`, navigate to `Routes.bankAccountOpening` instead of the current success view.

- [ ] Steps: failing widget tests (fields hidden when flag off; shown when missing; submit disabled until filled; payload carries `id_number`, `gender`, `address`; success routes to opening page) -> run FAIL -> implement -> PASS -> commit `feat(kyc): BVN step collects gender and address for account opening`.

### Task 12 (mobile): opening, phone re-verify, account card, signup placement

**Files:** Create `lib/features/bank_account/presentation/pages/bank_account_opening_page.dart`, `bank_account_phone_page.dart`, `lib/features/bank_account/presentation/widgets/bank_account_card.dart`; Modify `lib/core/routes/routes.dart`, `app_router.dart`, `lib/features/dashboard/presentation/widgets/balance_card.dart` (or the Home column that hosts it), `lib/features/auth/presentation/pages/set_pin_page.dart:147` (after PIN, if `anchorEnabled` and `kycLevel == tier_1` go to `Routes.kycBvn` with a "Later" action to Home); Test: `test/features/bank_account/*_page_test.dart`, `bank_account_card_test.dart`, `test/core/routes/bank_account_routes_test.dart`

**Interfaces / behaviour:**
- Opening page polls `status()` every 3 s up to 60 s: `active` -> success view with number, bank, name, Copy and Share; `phone_reverify` -> phone page; `kyc_rejected`/`kyc_error` -> server `message` + "Back to Home"; timeout -> "We will notify you when your account is ready" + Home.
- Phone page: masked BVN phone ("We will send a code to 0803****21, the phone on your BVN") or a phone field when `needs_phone_input`; OTP entry (6 digits, resend with cooldown countdown like forgot password); on confirm -> opening page.
- Account card on Home: `active` -> Providus number, name, copy, share; `enabled` and no account -> "Get your account number" CTA to `Routes.kycBvn`; `enabled:false` -> nothing (today's UI unchanged).
- Copy has no dashes; design-system components only.

- [ ] Steps: failing widget tests per state (incl. poll timeout with fake clock, `enabled:false` renders nothing, Later goes Home) -> run FAIL -> implement -> PASS -> `flutter analyze` clean -> commit `feat(bank-account): opening flow, BVN phone re-verify and home account card`.
- [ ] Final: push `main`; build staging APK only if the lead asks; SOP entry in `timpbills/docs/sop/` and checklist ticks; report to the lead (about 15 lines + ledger path `timp/docs/ledgers/2026-12-02-anchor-phase2-accounts/`).
