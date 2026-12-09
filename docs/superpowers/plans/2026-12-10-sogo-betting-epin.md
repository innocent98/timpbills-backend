# Betting wallet funding and ePIN via Sogo (Implementation Plan)

> **STATUS: DRAFT, to approve.** Stage 1 (research and plan) only. Nothing is built. Adebayo can answer **"approve with defaults"** to every question in section 2.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Users fund a betting account (14 Nigerian operators) and buy airtime recharge-card packs (ePIN) from their Timpbills wallet, through Sogo, on staging first. Bills (airtime, data, electricity, cable, education) stay on VTPass. A last section plans cashback on VTPass bills.

**Architecture:** Both products are new transaction types that go through the existing `BillService._execute_bill` (pending tx, spend lock, Anchor book transfer, then provider), exactly like gift cards. Sogo gives the final answer by signed webhook; a 2-minute sweep is the backstop; a refund is a separate `refund` row. A new small piece stores secrets (ePIN images, and from now on gift card codes and WAEC PINs) encrypted at rest.

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Celery, Redis, `app/integrations/sogo/`, AES-256-GCM key ring (`app/core/pii_crypto.py`), pytest. Flutter: Riverpod, go_router, design system (`AppText`, `AppButton`, `BrandTextField`, `context.semantic`).

**Spec:** No separate spec. Inputs: `docs/sop/2026-11-27-gift-cards-sogo.md`, `docs/superpowers/plans/2026-11-27-sogo-gift-cards.md`, Sogo's public OpenAPI file `https://developer.sogo.africa/openapi/partner-v1.json` (read 2026-12-09), research notes in `/Users/adebayovictor/Library/Application Support/Claude-Work/side-session-notes/local_bafccc90-f5e3-489f-836a-e1f4d3da6be1/`.

## Global Constraints

- Sandbox only on staging. Never call live Sogo endpoints. Never print the Sogo key, secret or webhook secret.
- Every backend PR targets `develop`, branch prefix `feature/`, `fix/` or `docs/` (never `claude`). Mobile commits go straight to `main`, only after the backend is on staging.
- No AI attribution in commits or PR bodies (no Co-Authored-By, no Claude-Session, no "Generated with").
- Local checks only: lint, format, type-check and the tests of touched files. No full suite, no e2e, no coverage on the Mac. CI runs the rest. State this in every sub-session brief.
- Money rules are copied from bills: one PIN entry covers money actions for 5 minutes (`require_pin_token`, stateless), `Idempotency-Key` required, webhook is the source of truth (polling is only a faster UI hint), refund is a separate `type=refund` row linked by `meta.original_reference`, a 404 alone never refunds.
- Mobile uses the design system only: `AppText`, `AppButton`, `BrandTextField`, `context.semantic.*`, no raw `Text`, `ElevatedButton`, `TextField`, no hard-coded colours. No dashes in text users see.
- Secrets (ePIN images, codes, PINs) are never logged, never in push or email, never in `webhook_events.raw`, never in the idempotency cache, never in admin APIs.
- Doc rule: the FE guide uses only payloads copied from live staging captures.

## 1. Read this first (plain words)

What the research found, and where it differs from what the brief assumed.

| # | Finding | Why it matters |
|---|---|---|
| 1 | **Betting is fully documented** by Sogo (OpenAPI file, section 3). 14 operators, a verify step that returns the account holder, one fund call. | We can build it as designed. |
| 2 | **Sogo's betting answer is always "processing" first**, even in sandbox. The result comes by webhook (`transaction.completed`, `transaction.failed` then `transaction.refunded`). | The purchase never finishes inside the request. Same shape as gift cards, so the existing webhook and sweep pattern fits. |
| 3 | **Betting pays us about nothing.** Sogo's rates page: 0% on 9 operators, 0.05% to 0.2% (cap ₦120 to ₦400) on 5 operators, depending on our agent tier. A non-agent pays Sogo a flat ₦99 fee. | If we charge the user nothing we earn nothing. Decision N2. Betting cannot fund cashback. |
| 4 | **ePIN is not exam PINs.** It is **airtime recharge-card packs**: MTN, Glo, Airtel, 9mobile, values ₦100, ₦200, ₦500, ₦1,000, 10 cards per pack, 1 to 5 packs per order (₦1,000 to ₦50,000). WAEC and JAMB are separate Sogo fees and stay on VTPass. | A narrower product than "ePIN" sounds. Decision N1. |
| 5 | **ePIN cards arrive as a picture** (a WebP image of the 10-card pack, inline base64 plus a download link that needs the secret key). The OpenAPI file lists no text PIN field. | We store and show an image, not text. The probe in Task 1 confirms the real field list. |
| 6 | **ePIN commission is real:** 0.5% (Silver) to 2% or 3% (Platinum), cap ₦250 to ₦1,500 per order. Betting is near 0 (finding 3). | ePIN can carry a margin without a user fee. |
| 7 | **There is no encryption at rest today.** The brief says "encrypted at rest like the gift-card items". It is not so: `GiftCardCodeStore.store_codes` writes `delivered_items` as plain JSON in `tx.meta` (`app/services/gift_card_service.py:455-470`), and so do WAEC PINs (`_persist_delivered_items`, `bill_service.py:1895`). Protection today is masking in admin, removal from the list API (`without_delivered_items`) and log scrubbing. The SOP and checklist both list "encrypt delivered items at rest" as an open follow-up. | ePIN images are the most valuable secrets we have held. Task 3 builds the encryption first and moves gift cards and WAEC onto it. Security-critical. |
| 8 | **Our Sogo key may not allow bills.** Scopes are chosen when a key is made. Bills need `bills:read` and `bills:write`, plus Sogo KYC tier 2 on the account. Live also needs a paid Agent Tier. A key without the scope gets `403 invalid_scope`. The code and config cannot tell us (the key sits only in the encrypted staging env, which this plan must not read). | Task 1 is a probe that prints status codes only. Section 4 says what Adebayo asks Sogo. |
| 9 | **Sogo sandbox cannot show real PINs or return old transactions** (`GET /v1/transactions/{ref}` is 404 in sandbox, wallet is a fixed ₦1,000,000). | Delivery of real ePIN images is verifiable only on the first live purchase. Marked "not verified live" in the FE guide. |
| 10 | The outbound limit service says "bills and gift cards never count" (`app/services/outbound_limit_service.py:6`). Betting funding is a cash-out route (money to a third-party wallet that can be withdrawn), so the brief asks it to count. | Decision N4: add `betting_funding` to `COUNTED_TYPES`. |

## 2. Decisions for Adebayo (answer "approve with defaults")

| ID | Question | Recommended default |
|---|---|---|
| N1 | Build ePIN knowing it is airtime recharge-card packs (not exam PINs), delivered as an image? | **Yes, build it second**, called "Recharge cards". Sold at face value. Exam PINs stay on VTPass. |
| N2 | What does the user pay on top of the amount for betting funding? | **₦50 flat per funding**, shown before the user confirms. Sogo gives us about 0%, so ₦0 would earn nothing. Setting `BETTING_FEE_NGN`, changeable without a release. |
| N3 | Betting limits? | Minimum ₦100 (or the operator's own minimum if higher, Sogo returns it at verify). Per funding ₦50,000. Per day ₦100,000 and 10 fundings. No betting in the first 24 hours of an account (same as gift cards). |
| N4 | Does betting count toward the shared daily sending limit (₦200k tiers 0 to 2, ₦5M tier 3)? | **Yes.** Betting plus bank and Timpbills transfers share one daily total. Bills and gift cards still do not count. |
| N5 | 18 and over only, checked from the BVN date of birth? | **Yes.** A user with no date of birth on file is refused with a clear message. Betting is hidden from the tile row for under-18s. |
| N6 | Which operators? | **All 14.** A setting can hide any of them later. |
| N7 | Your task: create a Sogo sandbox key with **bills read and bills write** ticked (needs Sogo KYC tier 2 on your Sogo account) and put it in the staging env as `SOGO_BILLS_SECRET_KEY` (falls back to `SOGO_SECRET_KEY` if you tick all scopes on the old key). Whether the existing staging webhook URL also receives bill events is not documented (ask Sogo, section 4 question 6); if Task 2 sees no event, add the same URL for bills in the Sogo dashboard. | Do this as soon as you approve. Task 1 cannot start without it. |
| N8 | Encrypt every secret we hold for users (ePIN images, gift card codes, WAEC and JAMB PINs) and encrypt the existing rows too? | **Yes**, one-off script, dry run first. |
| N9 | ePIN limits? | Per order ₦20,000, per day ₦50,000 and 5 orders, no purchase in the first 24 hours. (They are cash-like and resellable, so they follow gift card rules.) |
| N10 | Must the user enter the PIN again to view a card image later? | **No**, being logged in is enough (same as gift card codes and WAEC today). Later hardening if you want it. |
| N11 | Cashback numbers (section 8)? | 30% of the commission VTPass pays us, capped ₦100 per bill and ₦1,000 per user per month, airtime, data, cable and electricity only, off until you switch it on. |

## 3. What Sogo supports (verified from the OpenAPI file, 2026-12-09)

Base `https://api.sogo.africa/v1`, sandbox `https://sandbox.sogo.africa/v1`. Bearer secret key. Keys: `sogo_sk_test_*` sandbox. Scopes `bills:read` (catalogue, verify, rates, stock) and `bills:write` (purchases). Missing scope is `403 invalid_scope`; also `kyc_tier_insufficient`, `agent_tier_required`. Rate limits: sandbox 10 requests a minute (same as gift cards), live 300.

**Betting**
- `POST /v1/bills/bet-funding/verify-account` body `{provider, account_id}`. 200: `{"message":"Account verified successfully.","validation":{"name","username","account_identifier","provider","provider_label","min_payable_amount"}}`. A second sandbox shape exists (`account_id`, `account_name:"Sandbox Account"`, `is_valid`), so the parser must accept both. Sandbox: an id ending `0000` gives 422 `{message, errors}`; anything else a canned profile.
- `POST /v1/bills/bet-funding` header `Idempotency-Key` (required), body `{provider, account_id, amount}`. 201, `{"message","transaction":{id, reference ("BILL…"), type, status{value,is_final}, amount{raw,formatted,currency}, fee{raw}, net_amount, description, metadata{bill_type,provider,account_identifier,account_name}, failure_reason, timestamps…},"upgrade_hint"}`. **The first status is always `processing`.** Poll `GET /v1/transactions/{reference}` or wait for `transaction.completed` / `transaction.refunded`.
- Sandbox outcome is the **last 4 digits of `account_id`**: `0000` refunded by webhook, `9999` stuck with no webhook, anything else completed by webhook. (Gift cards used the amount, bills use the account id.)
- Operator slugs: `1xbet, bangbet, bet9ja, betking, betland, betlion, betway, cloudbet, livescorebet, merrybet, naijabet, nairabet, sportybet, supabet`. Labels from `GET /v1/bills/catalog` (type `betting`).
- Min and max per operator: only `min_payable_amount` at verify. Max is not documented. Wallet funding of the Sogo wallet is not documented.
- Failure: Sogo sends `transaction.failed` and then `transaction.refunded` (full refund to Sogo's own wallet). A failed buy can be retried only with a **new** key.
- Lost response: `GET /v1/transactions/{idempotency-key}?type=bill_payment`; 404 means never created, so the same key is safe to replay.

**ePIN**
- `GET /v1/bills/epin-stock` → `{"stock":{"MTN":{"100":45,…},"GLO":…,"AIRTEL":…,"T2MOBILE":…},"pack_size":10,"max_packs_per_transaction":5}` (two shapes in the file, one with arrays; accept both).
- `POST /v1/bills/epin` body `{network (mtn|glo|airtel|t2mobile), denomination (100|200|500|1000), quantity (1 to 5)}`, key required. Charge = denomination × 10 × quantity minus our discount. Response `transaction.epin_cards[]`: `{id, network, denomination, pieces_count:10, image_url (data:image/webp;base64,…), download_url (GET /v1/bills/epin/vouchers/{id}/image, needs a secret key)}`, `is_epin:true`.
- **The webhook omits `epin_cards`.** Fetch with `GET /v1/transactions/{reference}`. Retention is not documented.
- Messages: "Your ePINs are ready…", "…is being processed…", "ePIN purchase failed. Your wallet has been refunded."

**Pricing:** `GET /v1/bills/discount-rates` → `{data:{tier, currency, rates:{category:{label, providers:{slug:{mode, value, cap}}}}}}`. Rates equal the public cashback table `https://sogo.africa/rates`: betting 0 to 0.2%, ePIN 0 to 3% (Platinum), airtime 1% (Silver) to 3% (Platinum). Partner purchases are debited net of the discount.

## 4. What Adebayo must ask or do

**Ask Sogo (support, https://sogo.africa/contact):**
1. Does our sandbox key carry `bills:read` and `bills:write`? If not, we make a new key (N7). Is a bills key different from the gift card key?
2. Live: Agent Tier price and which tier gives which betting and ePIN discount. Is KYB needed for live bills (docs say no)?
3. How do we fund the Sogo wallet for live bills, and what is the minimum balance? Can we get a low-float alert or webhook?
4. Betting: the maximum amount per funding, per operator minimums, which operators actually settle instantly, and what a refund looks like for a funding the operator rejected.
5. ePIN: do the cards come as text (serial and PIN) as well as the image? How long can we re-fetch a purchased pack?
6. Is the webhook secret per account (one URL for gift cards and bills) or per product?

**Adebayo's own tasks:** N7 (the key), then nothing else until live. Live keys, the Agent Tier purchase and the live webhook stay parked until he calls production.

## 5. File structure

Backend (new unless marked):
- `app/integrations/sogo/client.py` (modify): bill methods, amount parsing for `{raw, formatted}`.
- `app/integrations/sogo/schemas.py` (modify): `SogoBetAccount`, `SogoEpinStock`, `SogoTransaction` gains `epin_cards`, `provider_cost`.
- `app/integrations/sogo/fake.py` (modify): fake bills with the sandbox last-4-digits rule.
- `app/core/sealed.py`: `seal_json`, `open_json` (AES-GCM through `pii_crypto`).
- `app/db/models/epin_pack.py` + migration: encrypted pack images.
- `app/services/sealed_delivery.py`: store and read sealed delivered items and packs, one place.
- `app/services/betting_service.py`: providers, verify (with cache), limits, fee.
- `app/services/epin_service.py`: stock, limits, price.
- `app/services/sogo_bill_finaliser.py`: applies Sogo outcomes to betting and ePIN transactions, plus `find_sogo_tx`.
- `app/services/bill_service.py` (modify): `purchase_betting`, `purchase_epin`.
- `app/api/v1/endpoints/betting.py`, `epin.py`; `app/schemas/betting.py`, `epin.py`.
- `app/api/v1/endpoints/webhooks.py` (modify): route by tx type.
- `app/workers/tasks/sogo_bill_tasks.py`: reconcile sweep, ePIN pack fetch.
- `app/db/models/_enums.py` (modify): `betting_funding`, `epin`. Migration like `202611270100_add_gift_card_tx_type.py`.
- `app/services/outbound_limit_service.py` (modify): count betting.
- `app/core/config.py`, `app/api/deps.py` (flags `BILL_BETTING_ENABLED`, `BILL_EPIN_ENABLED` in `SERVICE_FLAGS`), `app/services/notification_service.py` (labels, `epin_ready` event), `app/utils/masking.py` (mask account ids and packs).
- `scripts/sogo_bills_probe.py`, `scripts/seal_delivered_items.py`, `scripts/capture_betting_epin.py`.

Mobile (`../timpbills/lib/features/`): `betting/` (data, domain, presentation), `epin/` (same), shared receipt widgets under `core/widgets/feedback/` (reuse `ReceiptCard`, `BillReceiptView`, `DeliveredItemsList`), routes in `core/routes`.

## 6. Task list (small PRs)

Order: **PR1** probe and client, **PR2** encryption (can run beside PR1), **PR3** betting backend, **PR4** ePIN backend, **PR5** captures, FE guide, SOP, checklist, **M1** betting app, **M2** ePIN app, **M3** history and pay again. At most 2 sessions at once. Security-critical tasks marked **OPUS REVIEW** (one Opus review of the PR; Sonnet implements and does routine review).

### Task 1 (PR1, branch `feature/sogo-bills-client`): probe, client, fake

**Files:** modify `app/integrations/sogo/client.py`, `schemas.py`, `fake.py`, `factory.py`; create `scripts/sogo_bills_probe.py`; tests `tests/integrations/test_sogo_bills_client.py`.

**Interfaces:**
- Produces on `SogoClient`:
  - `async def bet_verify_account(self, *, provider: str, account_id: str) -> SogoBetAccount`
  - `async def bet_fund(self, *, provider: str, account_id: str, amount: Decimal, idempotency_key: str) -> SogoTransaction`
  - `async def epin_stock(self) -> SogoEpinStock`
  - `async def epin_buy(self, *, network: str, denomination: int, quantity: int, idempotency_key: str) -> SogoTransaction`
  - `async def get_bill_transaction(self, ref_or_key: str, *, by_key: bool) -> SogoTransaction` (adds `?type=bill_payment` when `by_key`)
  - `async def discount_rates(self) -> dict`
- Produces schemas: `SogoBetAccount(name: str, username: str | None, account_identifier: str, provider: str, provider_label: str, min_payable_amount: Decimal | None)`; `SogoEpinStock(stock: dict[str, dict[int, int]], pack_size: int, max_packs: int)`; `SogoTransaction` gains `epin_cards: list[dict] = []` and `provider_cost: Decimal | None`.
- Bills use `SOGO_BILLS_SECRET_KEY` when set, else `SOGO_SECRET_KEY`.

- [ ] **Step 1: Write the probe** `scripts/sogo_bills_probe.py`: runs on the staging server (inside the API container, so the key never leaves it), calls `GET /bills/catalog`, `GET /bills/discount-rates`, `GET /bills/epin-stock`, `POST /bills/bet-funding/verify-account` with sandbox id `12341234` and `12340000`; prints **only** HTTP status, error `code`, and the list of JSON key names (never values, never the key). Adebayo or the lead runs it once.
- [ ] **Step 2: Run the probe on staging.** Expected: 200 on all four, 422 on `12340000`. A `403 invalid_scope` means N7 is not done yet: stop and tell the lead. Save the key-name output to `docs/captures/sogo-bills-sandbox/00-probe-keys.txt`.
- [ ] **Step 3: Write failing parser tests** from the OpenAPI examples (copy the example bodies into the test file as literals): `test_parse_bet_transaction_amount_object` asserts `SogoTransaction.amount_ngn == Decimal("2000")` when `amount` is `{"raw":2000,…}`; `test_parse_verify_both_shapes` asserts both verify shapes parse; `test_epin_cards_kept_but_never_in_error_text` asserts a failure `SogoTemporaryError` message holds no card data; `test_get_by_key_adds_type_query`.
- [ ] **Step 4: Implement** the methods above. `_parse_transaction` reads `amount.raw` and `metadata`; `epin_cards` is copied as given (images stay out of every log line). Idempotency header and error mapping reuse `_post` and `_handle` unchanged (`409` stays temporary, `422` permanent, code `insufficient_funds` stays recognisable).
- [ ] **Step 5: Extend `FakeSogoClient`**: last four digits of `account_id` choose `completed`, `refunded` or stuck; fake `epin_buy` returns a tiny valid WebP data URI. Test `test_fake_bet_outcomes_by_last_four`.
- [ ] **Step 6: Local checks** (lint, format, type-check, the new test file and `tests/integrations/test_sogo_client.py`). **Step 7: Commit** `feat(sogo): bills client, fake and sandbox probe`.

### Task 2 (PR1 or PR1b): capture real sandbox webhook shape for bills

Gate for Tasks 4 and 5. The OpenAPI file shows two webhook shapes (`{transaction:{…}}` and an envelope with `data`). The gift card handler reads `data.reference`, `data.status`.

- [ ] **Step 1:** with the key from N7, make one sandbox funding (`bet9ja`, account `12341234`, ₦100) through a one-off script on staging; the existing `/webhooks/sogo` stores the event (`webhook_events.raw` is scrubbed but keeps status and ids). Read that row (names only) and save the shape to `docs/captures/sogo-bills-sandbox/01-webhook-completed.json`.
- [ ] **Step 2:** repeat for `12340000` (refunded) and `12349999` (stuck). Save `02-…`, `03-…`.
- [ ] **Step 3:** if the shape differs from `data.status.value`/`data.reference`/`data.idempotency_key`, note the exact keys at the top of Task 5.

### Task 3 (PR2, branch `feature/sealed-delivery`): encrypt delivered secrets. **OPUS REVIEW**

**Files:** create `app/core/sealed.py`, `app/services/sealed_delivery.py`, `app/db/models/epin_pack.py`, migration `2026121x_epin_packs.py`, `scripts/seal_delivered_items.py`; modify `app/services/gift_card_service.py` (`store_codes`), `app/services/bill_service.py` (`_persist_delivered_items`, items readers around lines 2141 and 2176), `app/api/v1/endpoints/transactions.py`, `app/utils/masking.py`; tests `tests/core/test_sealed.py`, `tests/services/test_sealed_delivery.py`.

**Interfaces:**
- `def seal_json(obj: object) -> str` and `def open_json(token: str) -> object` in `app/core/sealed.py`: `json.dumps` then `encrypt_pii`, so the key ring, key ids and rotation already work. Raise `PiiCryptoNotConfigured` when keys are missing (no silent plaintext fallback).
- Stored form in `tx.meta`: `{"delivered_items_sealed": "<token>", "codes_status": "delivered"}`; the plain key `delivered_items` is no longer written.
- `def read_delivered_items(tx: Transaction) -> list[dict]` in `sealed_delivery.py`: returns sealed items opened, or legacy plain items (until the script has run), never raises into the API (logs `error` and returns `[]` on a bad token).
- `EpinPack` model: `id uuid pk, transaction_id fk unique with index (transaction_id, idx), idx int, sogo_pack_id str, network str, denomination int, content_type str, ciphertext LargeBinary, created_at`. Ciphertext is `AESGCM` over the raw WebP bytes with the tx reference as associated data. `def store_pack(db, tx, idx, meta, image_bytes) -> None` and `def read_pack(db, tx, idx) -> tuple[str, bytes] | None`.

- [ ] **Step 1: Tests first.** `test_seal_roundtrip_and_tamper` (flip one byte, `open_json` raises `ValueError`), `test_old_key_still_opens_after_rotation`, `test_store_codes_writes_no_plaintext` (after `GiftCardCodeStore.store_codes`, `json.dumps(tx.meta)` does not contain the code string), `test_waec_items_sealed`, `test_read_delivered_items_handles_legacy_plain`, `test_transaction_detail_still_returns_items_to_owner`, `test_admin_view_still_masked`, `test_pack_ciphertext_not_image_bytes`, `test_pack_read_wrong_aad_fails`.
- [ ] **Step 2:** implement; change the three writers and two readers to the helpers. `without_delivered_items` also strips `delivered_items_sealed`.
- [ ] **Step 3:** `scripts/seal_delivered_items.py [--apply]`: dry run by default, prints counts only. For each tx with plain `delivered_items`, seal, remove the plain key, commit in batches of 100. Idempotent.
- [ ] **Step 4:** migration for `epin_packs`: one head, upgrade and downgrade round trip on a scratch database.
- [ ] **Step 5:** local checks, commit `feat(security): encrypt delivered items and ePIN packs at rest`. After merge and staging deploy, run the script on staging (dry run, then apply on the lead's word).

### Task 4 (PR3, branch `feature/sogo-betting`): betting backend. **OPUS REVIEW** (money movement)

**Files:** as in section 5 for betting; tests `tests/services/test_betting_service.py`, `tests/api/test_betting_purchase.py`, `tests/api/test_betting_verify.py`, `tests/api/test_webhooks_sogo_bills.py`, `tests/workers/test_sogo_bill_tasks.py`, `tests/services/test_outbound_limit_betting.py`.

**Interfaces:**
- Consumes: Task 1 client, Task 3 not needed.
- Produces:
  - `TransactionType.betting_funding`; settings `BILL_BETTING_ENABLED=False`, `BETTING_FEE_NGN=Decimal("50")`, `BETTING_MIN_NGN=Decimal("100")`, `BETTING_MAX_PER_TX_NGN=Decimal("50000")`, `BETTING_DAILY_LIMIT_NGN=Decimal("100000")`, `BETTING_DAILY_MAX_COUNT=10`, `BETTING_MIN_ACCOUNT_AGE_HOURS=24`, `BETTING_MIN_AGE_YEARS=18`, `BETTING_ALLOWED_PROVIDERS=""`.
  - `BettingService.list_providers() -> list[BettingProvider(slug, label)]` (cached 10 minutes, falls back to the 14 static slugs).
  - `BettingService.verify_account(user, provider, account_id) -> VerifiedBetAccount(provider, account_id, account_name, min_amount)`; stores a Redis marker `betting:verified:{user}:{provider}:{account_fp}` for 15 minutes.
  - `BillService.purchase_betting(*, user, provider, account_id, amount, expected_amount) -> BillResult`.
  - `SogoBillFinaliser.apply_sogo_status(tx, status, *, sogo_reference, source, reason=None, epin_cards=None, provider_cost=None) -> str` (returns `held`, `completed`, `refunded`, `refund_healed`, `already_processed`, `ops_review`, like the gift card finaliser).
  - `find_sogo_tx(db, *, idempotency_key, sogo_reference) -> Transaction | None` across `gift_card`, `betting_funding`, `epin`.
- Endpoints (all under `/bills/betting`): `GET /providers`, `POST /verify`, `POST ""` (purchase), `GET /recent` (last 5 distinct provider and account the user funded, with name; no new table).
- Error codes: `UNKNOWN_BETTING_PROVIDER` 400, `BETTING_ACCOUNT_INVALID` 422 (verify refused), `BETTING_ACCOUNT_NOT_VERIFIED` 409, `BETTING_LIMIT` 422 with `details.reason` one of `min_amount | per_tx | daily_amount | daily_count | account_age | underage | dob_missing | daily_total`, `PRICE_CHANGED` 409 (fee changed), `BETTING_PROVIDER_UNAVAILABLE` 503. Money errors reuse bills (`INSUFFICIENT_BALANCE` 402, `ANCHOR_PURCHASE_ERRORS`, spend lock).

- [ ] **Step 1: Failing tests (service).** `test_fee_is_flat_and_total_is_amount_plus_fee`; `test_limits_reasons` (one assertion per reason above, including underage from a date of birth 17 years 364 days ago and `dob_missing` when `date_of_birth` is null); `test_betting_counts_toward_outbound_daily_total` (a ₦150k betting plus a ₦60k transfer on a tier 1 user raises `LimitExceeded("daily")`); `test_account_id_normalised` (`"  12345678 "` becomes `"12345678"`, rejects over 30 characters or symbols).
- [ ] **Step 2: Failing tests (API).** purchase without prior verify gives 409 `BETTING_ACCOUNT_NOT_VERIFIED`; purchase after verify creates a tx `processing`, debit once, response carries no account name from the client; same `Idempotency-Key` twice gives one tx; a different key for the same account while the first is in flight gives 409 (per-user lock `betting:purchase_lock:{user}`, fail closed on Redis error like gift cards); `expected_amount` wrong gives `PRICE_CHANGED` with `current_amount`; missing PIN token gives 401; old app build gives 426.
- [ ] **Step 3: Failing tests (outcomes).** `transaction.completed` webhook sets `success` once and a repeat is `deduped`; `transaction.failed` then `transaction.refunded` creates exactly one `refund` row and one credit (second event is `already_processed`); `refunded` after `completed` goes to `needs_ops_review` and moves no money; webhook arriving before `bet_fund` returns (row-lock race) leaves one final state; unknown reference is acknowledged and ignored; bad signature gives 401.
- [ ] **Step 4: Failing tests (sweep).** `test_sweep_replays_unacknowledged_after_30_min_with_same_key`; `test_sweep_404_on_acknowledged_holds_and_never_refunds`; `test_stuck_after_24h_flags_ops_review` (the `9999` sandbox case); `test_sweep_skips_ops_flagged_rows_and_isolates_errors`.
- [ ] **Step 5: Implement.** `purchase_betting` mirrors `purchase_gift_card`: guard not frozen, per-user Redis lock, check limits (including `OutboundLimitService.check` inside the lock), verify marker, build `meta` (`service_id:"betting"`, `provider:"sogo"`, `bet_provider`, `bet_provider_label`, `account_id`, `account_name`, `account_fp`, `sogo_idempotency_key` written **before** the call, `aml:{category:"betting"}`), call `_execute_bill(tx_type=betting_funding, amount=amount+fee, fee=fee, provider_fn=…)`. The provider function returns the pending placeholder with `code="sogo_processing"` (initial status is always processing). Permanent failure code `insufficient_funds` logs an ERROR "sogo float exhausted" like gift cards.
- [ ] **Step 6: Webhook routing.** In `webhooks.py` replace `find_gift_card_tx` by `find_sogo_tx`; pick `GiftCardFinaliser` for `gift_card`, `SogoBillFinaliser` otherwise. Gift card behaviour unchanged (its tests stay green).
- [ ] **Step 7: Sweep.** `reconcile_sogo_bills` every 120 s in `celery_app.py`: reads `GET /transactions/{key}?type=bill_payment`; same rules as the gift card sweep (promote its private helpers to public names in a no-behaviour-change commit first).
- [ ] **Step 8: AML hooks.** Flag, never block: on create, count distinct users who funded the same `account_fp` in 24 hours; at 3 or more set `meta.aml_flags=["shared_betting_account"]` and log ERROR `aml_flag` on both rows. `account_fp` is the blind index (`app/core/pii_crypto.py`) of provider plus account id. Admin masking shows the last 4 digits of `account_id`.
- [ ] **Step 9:** notification labels (`betting_funding` → "Betting funding") and success push "Your betting account was funded"; failure uses the existing refund push. Add tile flag to `SERVICE_FLAGS` and `/bills/services`.
- [ ] **Step 10:** migration (enum values `betting_funding` and `epin` in one file, autocommit block, no-op downgrade). Local checks, commit `feat(betting): fund betting accounts through Sogo`.

### Task 5 (PR4, branch `feature/sogo-epin`): ePIN backend. **OPUS REVIEW** (secret storage, depends on Tasks 3 and 4)

**Files:** `app/services/epin_service.py`, `app/api/v1/endpoints/epin.py`, `app/schemas/epin.py`, additions to `bill_service.py`, `sogo_bill_finaliser.py`, `sogo_bill_tasks.py`, config; tests `tests/services/test_epin_service.py`, `tests/api/test_epin_purchase.py`, `tests/api/test_epin_images.py`, `tests/workers/test_epin_fetch.py`.

**Interfaces:**
- Settings `BILL_EPIN_ENABLED=False`, `EPIN_MAX_PER_TX_NGN=Decimal("20000")`, `EPIN_DAILY_LIMIT_NGN=Decimal("50000")`, `EPIN_DAILY_MAX_COUNT=5`, `EPIN_MIN_ACCOUNT_AGE_HOURS=24`.
- `EpinService.stock() -> SogoEpinStock` (cache 60 s); `EpinService.price(denomination: int, quantity: int) -> Decimal` = `denomination * 10 * quantity` (face value, fee 0).
- `BillService.purchase_epin(*, user, network, denomination, quantity, expected_amount) -> BillResult`.
- Endpoints: `GET /bills/epin/stock`, `POST /bills/epin`, `GET /bills/epin/{reference}/packs/{index}/image` (owner only, `Cache-Control: no-store`, `Content-Type: image/webp`, decrypts on the fly).
- Error codes: `INVALID_EPIN_REQUEST` 422, `EPIN_OUT_OF_STOCK` 409 (checked against stock before any debit), `EPIN_LIMIT` 422 (`details.reason`), `EPIN_PROVIDER_UNAVAILABLE` 503.
- Transaction `meta`: `service_id:"epin"`, `network`, `denomination`, `quantity`, `pieces_per_pack:10`, `provider_cost` (from Sogo `amount.raw` on completion, for margin), `packs_status` (`pending | delivered | ops_review`), `pack_count`. The pack images themselves live only in `epin_packs`.

- [ ] **Step 1: Failing tests.** `test_price_is_face_value` (`price(500, 2) == Decimal("10000")`); `test_out_of_stock_refused_before_debit` (no tx row, no debit); `test_purchase_stores_packs_encrypted` (sync response with 1 pack: one `epin_packs` row, `ciphertext != image bytes`, `tx.meta` holds no base64); `test_completed_webhook_without_cards_sets_pending_then_fetch_stores` (webhook omits `epin_cards`, the fetch task reads `GET /transactions/{ref}`); `test_fetch_gives_up_after_24h_to_ops_review`; `test_image_endpoint_owner_only` (other user gets 404, not 403); `test_image_endpoint_headers`; `test_refund_after_packs_delivered_goes_to_ops_review` (never refund a delivered pack); `test_epin_response_and_idempotency_cache_hold_no_cards`.
- [ ] **Step 2: Implement** like gift cards: `purchase_epin` takes the same lock pattern (`epin:purchase_lock:{user}`), writes `sogo_idempotency_key` first, `_execute_bill(tx_type=epin, amount=price, fee=0)`. If the Sogo response is already `completed` with cards, the finaliser stores packs and marks success in one commit; otherwise `processing`.
- [ ] **Step 3:** `SogoBillFinaliser` ePIN branch: `completed` → `success`, `packs_status="pending"`, enqueue `fetch_epin_packs(reference)`; the task stores packs through `store_pack`, sets `packs_status="delivered"`, sends push `epin_ready` (text: "Your recharge cards are ready", no card data).
- [ ] **Step 4:** local checks, commit `feat(epin): buy recharge card packs through Sogo`.

### Task 6 (PR5, branch `docs/sogo-betting-epin-evidence`): staging captures, FE guide, SOP, checklist

- [ ] **Step 1:** write `scripts/capture_betting_epin.py` (pattern of `scripts/capture_gift_cards.py`) against staging with the real Sogo sandbox. Scenarios: providers, verify ok, verify `…0000` (422), purchase `…1234` completes by webhook, purchase `…0000` refunded (refund row), purchase `…9999` stays processing, idempotent replay, limits (per tx, daily, age, underage using a seeded under-18 test user), insufficient balance, missing PIN, ePIN stock, ePIN buy `mtn` 100 ×1, image fetch (status and headers only, bytes not saved), out of stock (stock value forced by fake only if sandbox cannot show it, labelled).
- [ ] **Step 2:** save under `docs/captures/betting-epin/` (placeholders for ids, names and phones; never real BVN or phone).
- [ ] **Step 3:** write `docs/fe-integration-guide-sogo-betting-epin.md` from those files only, with the verification table. Say plainly "not verified live": real operator crediting, real ePIN card content and text PINs, Sogo max amount, live webhook for bills.
- [ ] **Step 4:** SOP `docs/sop/2026-12-1x-sogo-betting-epin.md` and tick the checklist (section "Post-Anchor products" in `docs/checklist/master-build-checklist.md`). Update `docs/sop/2026-11-27-gift-cards-sogo.md` (codes are now sealed). Update the admin type label list in the marketing admin (follow-up PR in the marketing repo, one line).

### Tasks M1 to M3 (mobile, direct to `main`, after the backend is on staging)

Design rules for all three: read `features/gift_cards/presentation/pages/gift_card_status_page.dart` and the electricity page first (verify then amount), use `AppText.*`, `AppButton`, `BrandTextField`, `AmountInput`, `BillChipGrid`, `ReceiptCard`, `PaymentSheet`, `context.semantic.*` for every colour. Grep must show near zero `Color(0x`, zero raw `Text(`, `ElevatedButton`, `TextField` in the new presentation files. Poll `GET /transactions/{reference}` at the gift card cadence (3 s for 30 s, then 15 s, stop after 2 minutes with a "taking longer than usual, we will tell you" state). Wallet only, no `PendingBillIntent`.

- **M1 betting** (`features/betting/`): screen 1 operator grid (14 logos or letters, search); screen 2 account id (`BrandTextField`) with a **Verify** step that shows the account holder's name; screen 3 amount with quick chips (₦500, ₦1,000, ₦2,000, ₦5,000), the ₦50 fee line and the minimum from verify; confirm through `PaymentSheet` (PIN once per 5 minutes); status page (processing, success, failed with "refunded to your wallet" and the refund row); receipt; tile hidden for under-18s and when the flag is off. Tests: widget tests with fake repository for every state.
- **M2 ePIN** (`features/epin/`): network chips, denomination chips (₦100 to ₦1,000), pack stepper 1 to 5 with the total, out-of-stock chips greyed from `/stock`, confirm through `PaymentSheet`, status page, receipt that shows each pack image full width with **Save to photos** and **Share** (never pushed, never cached on disk beyond the user's explicit save; fetch the image with the bearer token through the image endpoint into memory).
- **M3 history and pay again:** transaction rows get titles and icons for the two types ("Betting funding, Bet9ja, ending 5678", "Recharge cards, MTN ₦500 x 1 pack"); the receipt page has **Pay again** (opens the flow prefilled; betting re-runs verify first); a "Recent accounts" row at the top of the betting account screen from `GET /bills/betting/recent`.

## 7. Review focus (inputs the spec does not mention but a user will hit)

1. **Webhook beats the buy response.** Sogo's webhook can reach us before our call returns; the tx must end in exactly one state (Task 4 step 3 test).
2. **Account id edge cases:** spaces, letters in an id, leading zeros, the user changing the id after verify. Expected: normalised, and a changed id is `BETTING_ACCOUNT_NOT_VERIFIED`, never a fund to an unverified id (Task 4 steps 1 and 2).
3. **Completed with no cards.** A completed ePIN webhook carries none; the app must show "preparing your cards", never an empty success (Task 5 step 1).
4. **Key rotation and bad tokens.** An old encryption key id must still open old data; a corrupt token must not 500 the transaction page (Task 3 step 1).
5. **Double tap and two devices.** Same key returns the same transaction; a second purchase while one is in flight is refused politely (Task 4 step 2).

## 8. Cashback on bills (plan note)

**Idea:** a user who pays for airtime, data, cable or electricity gets a small part of VTPass's commission back as wallet money. It is our own product funded from commission, paid as a `reward` transaction (the type phase 4 already added), voided on refund.

**What we store today: nothing.** VTPass returns `commission` and `commission_details` (`amount`, `rate`, `rate_type`, `computation_type`) on every success; the sync client drops them (`grep commission app/` finds no code). Our own captures show:

| Service | Rate seen | Source |
|---|---|---|
| Airtime | 3.5% to 4.0% percent | `docs/captures/vtpass-ambiguous-codes/*`, `vtpass-intl-airtime/*` |
| JAMB, WAEC | flat ₦100 | `docs/captures/vtpass-education/*` |
| WAEC registration | flat ₦150 | same |
| Showmax | 1% | same |

Watch out: **the amount differs between the pay answer and the requery answer for the same transaction** (airtime ₦50: ₦1.75 then ₦2; ₦15: ₦0.60 then ₦1.00), so a stored amount is noisy. Store the **rate and rate type** and compute our own amount: `commission = delivered_amount × rate / 100` for percent, `rate` for flat.

**Rule (defaults in N11):**
- Eligible: airtime, data, cable, electricity (percent-based). Not eligible: education and Showmax (flat or tiny), gift cards, betting, ePIN, international airtime, transfers.
- `cashback = min( floor_to_kobo(commission × 30%), ₦100 )`. The user always gets well under half of the commission, we keep at least 70%. Skip when below ₦1.
- Caps: ₦100 per bill, ₦1,000 per user per calendar month (Lagos), plus a global kill switch app setting `CASHBACK_ENABLED` (default off) and a monthly budget alarm when total cashback passes 50% of that month's commission.
- When paid: only after the bill is `success`. Refund before success pays nothing.
- Void on refund: a refund row on a bill that already paid cashback creates a `reward_clawback` debit (the type exists; deferred when the balance is short, like referral clawbacks in `referral_tasks.py`).
- Idempotent: one reward per original reference (`meta.original_reference`, lookup like `_find_reward_tx` in `referral_service.py`).
- Funding: Master to user book transfer through `AnchorMoneyService.stage_credit(purpose=BookPurpose.reward, …)`; the user's wallet mirror credits when Anchor confirms (phase 4 flow, same as referral rewards).
- Where it shows in the app: a line on the bill receipt ("Cashback ₦X, on its way" then "Cashback ₦X received"), a history row titled "Cashback", a push "You earned ₦X cashback", and a total on the Earn tab. Words are "cashback", never "bonus". No dashes in copy.
- AML: cashback is bounded by the caps; the AML session's rules can treat `reward` rows as non-cash-out.

**Tasks (small, backend first):**
- [ ] **C1 (ship first, collects data):** `BillPurchaseResponse` gains `commission_rate: Decimal | None`, `commission_rate_type: str | None`; `apply_provider_result` stores `tx.meta.provider_commission = {"rate","rate_type","computed_amount"}` on success. Tests from the capture files (`test_commission_from_airtime_capture`, `test_flat_commission_education`, `test_requery_after_pay_keeps_first_rate`). This PR changes no money. Start today so we have real data before the rate is set.
- [ ] **C2:** `CashbackService.compute(tx) -> Decimal` (pure) and `CashbackService.award(tx)` (staged `reward` tx plus book transfer), caps, kill switch, idempotency. **OPUS REVIEW** (money out).
- [ ] **C3:** clawback on refund, monthly budget alarm, admin overview line "cashback paid vs commission earned".
- [ ] **C4:** FE guide section from staging captures, mobile receipt line, history row, Earn tab total (design system only).

## 9. Self-review

- **Coverage:** betting (verify, fund, webhook, sweep, refund, limits, AML, admin, notification, mobile), ePIN (stock, buy, encrypted storage, image endpoint, mobile), encryption prerequisite, key scope, commission and cashback, FE guide, SOP, checklist: each has a task. Admin visibility is through the existing transaction list plus masking (Task 4 step 8, Task 6 step 4); no new admin endpoint.
- **Names checked:** `find_sogo_tx`, `SogoBillFinaliser.apply_sogo_status`, `read_delivered_items`, `store_pack`, `read_pack`, `purchase_betting`, `purchase_epin`, error codes and settings names are used the same way in every task.
- **Unknown on purpose, resolved by a probe or by Sogo:** real `epin_cards` field list, bills webhook shape (Task 2), key scope (Task 1), Sogo max amount and wallet funding (section 4).
- **Not in scope:** selling to Sogo, exam PINs on Sogo (VTPass keeps WAEC and JAMB), saved betting accounts table, card-funded purchases (cut at the public switch), production keys.
